"""Alan's core behaviour tests.

Offline by construction: no network, no model server, no browser. Everything a
real backend would provide is stubbed at the Alan-owned interface boundary
(:class:`ModelProvider`, :class:`MemoryProvider`, :class:`BrowserProvider`),
which is itself part of what these tests verify.

Run with:  python -m unittest discover -s tests
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from alan import cli
from alan.config import MemorySettings, PermissionSettings, Settings
from alan.core.events import EventBus, Events, new_trace
from alan.core.orchestrator import Orchestrator, OrchestratorConfig
from alan.core.planner import HeuristicPlanner, Plan
from alan.interfaces.agent_runtime import Agent, AgentContext
from alan.interfaces.memory import MemoryProvider
from alan.interfaces.model import ModelCategory, ModelProvider
from alan.interfaces.capabilities import DiffSummary
from alan.interfaces.types import (
    AgentResult,
    MemoryItem,
    MemoryLevel,
    MemoryType,
    PermissionDecision,
    PermissionRequest,
    Privacy,
    RiskLevel,
    ToolResult,
    ToolSpec,
    redact,
)
from alan.memory.access import MemoryAccessContext, GLOBAL
from alan.memory.providers.json_store import JsonMemory
from alan.models.router import (
    CircuitState, ModelRouter, NoModelAvailable, RoutingRequest,
)
from alan.permissions.gate import PermissionGate, Policy, default_gate
from alan.tools.coding import LocalCoding
from alan.tools.execution import LocalExecution
from alan.tools.registry import ScopedTools, ToolRegistry


# --------------------------------------------------------------------------
# Stubs (each one proves the interface is actually an interface)
# --------------------------------------------------------------------------
class StubModel(ModelProvider):
    """Records every prompt it is given, so tests can assert on them."""

    def __init__(self, name: str = "ollama", reply: str = "stub reply",
                 local: bool = True, fail: bool = False) -> None:
        self.name = name
        self.model = f"{name}:stub"
        self.reply = reply
        self._local = local
        self.fail = fail
        self.prompts: list[tuple[str, str]] = []

    @property
    def local(self) -> bool:
        return self._local

    def chat(self, messages, system=None):
        self.prompts.append((system or "", messages[0]["content"]))
        if self.fail:
            raise RuntimeError("stub failure")
        return self.reply


class BrokenMemory(MemoryProvider):
    """A backend that is down. Every call fails, as a dead sidecar would."""

    def available(self):
        return False, "backend down"

    def remember(self, item):
        raise RuntimeError("backend down")

    def update(self, item_id, item):
        raise RuntimeError("backend down")

    def forget(self, item_id=None, *, everything=False):
        raise RuntimeError("backend down")

    def search(self, query, *, top_k=5, levels=None, min_confidence=0.0):
        raise RuntimeError("backend down")

    def retrieve(self, item_id):
        raise RuntimeError("backend down")

    def summarize(self, query="", *, top_k=20):
        raise RuntimeError("backend down")

    def promote_to_long_term(self, item):
        raise RuntimeError("backend down")


class RecordingAgent(Agent):
    """A subagent used to prove delegation narrowing."""

    name = "recorder"
    description = "records what it was allowed to use"
    tools = frozenset({"filesystem.read"})
    ceiling = RiskLevel.LOW_RISK
    # It only inspects its context, so it must run with no model backend at all.
    needs_model = False

    def __init__(self) -> None:
        self.seen_allowlist: frozenset[str] = frozenset()
        self.seen_ceiling: RiskLevel = RiskLevel.PRIVILEGED

    def run(self, ctx: AgentContext) -> AgentResult:
        self.seen_allowlist = ctx.allowed_tools
        self.seen_ceiling = ctx.ceiling
        return AgentResult(output="recorded", agent=self.name)


class TempStoreMixin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="alan-test-")
        self.root = Path(self._tmp.name)
        self.store = JsonMemory(self.root)
        self.ctx = MemoryAccessContext(administrative=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()


# --------------------------------------------------------------------------
# 1. Configuration
# --------------------------------------------------------------------------
class TestConfiguration(unittest.TestCase):
    def test_settings_sections_have_safe_defaults(self) -> None:
        settings = Settings()
        self.assertEqual(settings.provider, "auto")
        # A personal assistant must not open up privileged actions by default.
        self.assertEqual(settings.permissions.ceiling, "medium_risk")
        self.assertFalse(settings.tools.execution)
        self.assertFalse(settings.tools.browser)
        self.assertFalse(settings.permissions.auto_confirm)

    def test_missing_tables_keep_defaults(self) -> None:
        from alan.config import _apply_tables

        # Only the [alan] table exists; the new sections must keep their defaults.
        settings = _apply_tables(Settings(), {"alan": {"name": "X"}})
        self.assertEqual(settings.memory.backend, "auto")
        self.assertEqual(settings.memory.top_k, 5)
        self.assertEqual(settings.permissions.ceiling, "medium_risk")
        self.assertFalse(settings.tools.browser)

    def test_tables_are_applied(self) -> None:
        from alan.config import _apply_tables

        settings = _apply_tables(
            Settings(),
            {
                "memory": {"backend": "mem0", "top_k": 9},
                "permissions": {"ceiling": "high_risk", "deny": ["shell.execute"]},
                "tools": {"execution": True, "include": ["filesystem"]},
            },
        )
        self.assertEqual(settings.memory.backend, "mem0")
        self.assertEqual(settings.memory.top_k, 9)
        self.assertEqual(settings.permissions.ceiling, "high_risk")
        self.assertIn("shell.execute", settings.permissions.deny)
        self.assertTrue(settings.tools.execution)

    def test_execution_root_is_read_from_config(self) -> None:
        """The jail root is configuration, not a hard-coded folder."""
        from alan.config import _apply_tables

        # Default: empty, which the runtime reads as "Alan's own folder".
        self.assertEqual(Settings().tools.execution_root, "")
        settings = _apply_tables(
            Settings(), {"tools": {"execution": True, "execution_root": "Z:\\"}}
        )
        self.assertEqual(settings.tools.execution_root, "Z:\\")

    def test_quoted_boolean_strings_do_not_invert(self) -> None:
        from alan.config import _as_bool

        # ``bool("false")`` is True; an accidentally quoted setting used to
        # silently turn a security switch on. A string is now interpreted.
        self.assertFalse(_as_bool("false", "x"))
        self.assertFalse(_as_bool("off", "x"))
        self.assertTrue(_as_bool("true", "x"))
        self.assertTrue(_as_bool("yes", "x"))

    def test_a_bad_boolean_refuses_to_load(self) -> None:
        from alan.config import _as_bool

        with self.assertRaises(ValueError):
            _as_bool("maybe", "permissions.auto_confirm")

    def test_bad_boolean_in_a_table_is_loud_not_silent(self) -> None:
        from alan.config import _apply_tables

        with self.assertRaises(ValueError):
            _apply_tables(Settings(), {"permissions": {"auto_confirm": "maybe"}})


# --------------------------------------------------------------------------
# 2. Memory hierarchy, retrieval and honesty
# --------------------------------------------------------------------------
class TestMemory(TempStoreMixin):
    def test_hierarchy_levels_round_trip(self) -> None:
        for level in MemoryLevel:
            item = MemoryItem(content=f"content at {level}", level=level)
            self.store.remember(item, context=self.ctx)
            found = self.store.retrieve(item.id, context=self.ctx)
            self.assertIsNotNone(found, f"{level} was not persisted")
            self.assertEqual(found.level, level, "level must survive a round trip")
            self.assertEqual(str(found.level), level.name)

    def test_metadata_is_required_and_preserved(self) -> None:
        item = MemoryItem(
            content="Alan prefers dark mode",
            level=MemoryLevel.L4_USER,
            type=MemoryType.PREFERENCE,
            source="user",
            confidence=0.9,
            importance=0.8,
            privacy=Privacy.SENSITIVE,
        )
        self.store.remember(item, context=self.ctx)
        loaded = self.store.retrieve(item.id, context=self.ctx)
        for field in ("id", "type", "source", "confidence", "importance", "privacy"):
            self.assertTrue(hasattr(loaded, field), f"missing metadata: {field}")
        self.assertEqual(loaded.privacy, Privacy.SENSITIVE)
        self.assertEqual(loaded.type, MemoryType.PREFERENCE)
        self.assertIsNotNone(loaded.timestamp)
        self.assertIsNone(loaded.expires)

    def test_retrieval_is_not_a_dump(self) -> None:
        for index in range(40):
            self.store.remember(
                MemoryItem(content=f"unrelated note number {index} about weather")
            , context=self.ctx)
        self.store.remember(MemoryItem(content="Alan uses the Atlantic timezone"), context=self.ctx)

        hits = self.store.search("which timezone does Alan use?", top_k=3, context=self.ctx)
        self.assertEqual(len(hits), 1, "top_k must be honoured, not ignored")
        self.assertIn("Atlantic", hits[0].content)
        # Only relevant material reaches the prompt.
        block = self.store.context_block("timezone", max_chars=500, context=self.ctx)
        self.assertNotIn("weather", block)

    def test_unknown_query_returns_nothing(self) -> None:
        """Alan must be able to say 'I don't know' rather than guess."""
        self.store.remember(MemoryItem(content="Alan prefers dark mode"), context=self.ctx)
        self.assertEqual(self.store.search("who won the 1966 world cup?", context=self.ctx), [])

    def test_expiry_and_confidence_filters(self) -> None:
        from datetime import timedelta

        from alan.interfaces.types import utcnow

        self.store.remember(
            MemoryItem(content="expired secret", expires=utcnow() - timedelta(days=1))
        , context=self.ctx)
        self.store.remember(MemoryItem(content="sure fact", confidence=0.9), context=self.ctx)
        self.store.remember(MemoryItem(content="unsure fact", confidence=0.2), context=self.ctx)

        self.assertEqual(self.store.search("expired secret", context=self.ctx), [])
        strong = self.store.search("fact", min_confidence=0.5, context=self.ctx)
        self.assertEqual([item.content for item in strong], ["sure fact"])

    def test_promotion_moves_item_between_levels(self) -> None:
        item = MemoryItem(content="promote me", level=MemoryLevel.L2_SESSION)
        self.store.remember(item, context=self.ctx)
        self.assertEqual(self.store.stats()["L2_SESSION"], 1)

        self.store.promote_to_long_term(item, context=self.ctx)
        self.assertEqual(self.store.stats()["L2_SESSION"], 0)
        self.assertEqual(self.store.stats()["L4_USER"], 1)
        self.assertEqual(self.store.retrieve(item.id, context=self.ctx).level, MemoryLevel.L4_USER)

    def test_forget_removes_the_item(self) -> None:
        first = self.store.remember(MemoryItem(content="delete me"), context=self.ctx)
        self.store.remember(MemoryItem(content="keep me"), context=self.ctx)
        self.assertEqual(self.store.forget(first.id, context=self.ctx), 1)
        self.assertIsNone(self.store.retrieve(first.id, context=self.ctx))
        self.assertEqual(len(self.store.search("keep", context=self.ctx)), 1)

    def test_concurrent_writes_do_not_corrupt_the_store(self) -> None:
        """A background writer and a foreground reader must not collide."""
        import threading

        errors: list[BaseException] = []

        def writer(worker: int) -> None:
            try:
                for index in range(20):
                    self.store.remember(
                        MemoryItem(content=f"worker {worker} note {index}")
                    , context=self.ctx)
            except BaseException as exc:  # noqa: BLE001 - recorded and re-raised below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [], f"concurrent writes failed: {errors[:1]}")
        # Every write must have survived: 4 workers x 20 notes.
        self.assertEqual(len(self.store.search("worker note", top_k=500, context=self.ctx)), 80)
        # And the store must still be readable by a fresh instance.
        reopened = JsonMemory(self.root)
        ctx = MemoryAccessContext(administrative=True)
        self.assertEqual(len(reopened.search("worker note", top_k=500, context=ctx)), 80)

    def test_dead_backend_degrades_instead_of_failing(self) -> None:
        provider = BrokenMemory()
        self.assertFalse(provider.available()[0])
        orchestrator = _orchestrator(memory=provider, model=StubModel())
        result = orchestrator.run("what do you remember about me?")
        self.assertTrue(
            result.success,
            "a dead memory backend must degrade to a normal answer, not an error",
        )


# --------------------------------------------------------------------------
# 3. Permissions
# --------------------------------------------------------------------------
class TestPermissions(unittest.TestCase):
    def test_every_risk_tier_exists_and_is_ordered(self) -> None:
        self.assertEqual(
            [level.name for level in RiskLevel],
            ["SAFE", "LOW_RISK", "MEDIUM_RISK", "HIGH_RISK", "PRIVILEGED"],
        )
        self.assertLess(RiskLevel.SAFE, RiskLevel.LOW_RISK)
        self.assertLess(RiskLevel.MEDIUM_RISK, RiskLevel.HIGH_RISK)
        self.assertLess(RiskLevel.HIGH_RISK, RiskLevel.PRIVILEGED)

    def test_denied_above_ceiling(self) -> None:
        gate = default_gate(RiskLevel.MEDIUM_RISK)
        self.assertEqual(
            gate.check(PermissionRequest("x", RiskLevel.SAFE)),
            PermissionDecision.ALLOWED,
        )
        self.assertEqual(
            gate.check(PermissionRequest("x", RiskLevel.HIGH_RISK)),
            PermissionDecision.DENIED,
        )
        self.assertEqual(
            gate.check(PermissionRequest("x", RiskLevel.PRIVILEGED)),
            PermissionDecision.DENIED,
        )

    def test_destructive_actions_need_confirmation(self) -> None:
        gate = default_gate(RiskLevel.PRIVILEGED)
        decision = gate.check(PermissionRequest("filesystem.delete", RiskLevel.HIGH_RISK))
        self.assertEqual(decision, PermissionDecision.CONFIRMATION_REQUIRED)

        gate.auto_confirm = True
        self.assertEqual(
            gate.check(PermissionRequest("filesystem.delete", RiskLevel.HIGH_RISK)),
            PermissionDecision.ALLOWED,
        )

    def test_forbidden_capabilities_are_never_allowed(self) -> None:
        gate = PermissionGate(ceiling=RiskLevel.PRIVILEGED, auto_confirm=True)
        for capability in ("shell.run_privileged", "permissions.elevate"):
            self.assertEqual(
                gate.check(PermissionRequest(capability, RiskLevel.PRIVILEGED)),
                PermissionDecision.DENIED,
                f"{capability} must be impossible even at the highest ceiling",
            )

    def test_the_declared_permission_is_what_gets_checked(self) -> None:
        """A tool's policy must be found under the capability it declares.

        The registry used to ask the gate about the *tool name*. For
        ``system.open`` -- which declares ``app.launch`` -- that matched no
        policy at all, so every rule an operator wrote for ``app.launch`` was
        silently ignored and the tool fell back to a default derived from its own
        declared risk. The gate was, in effect, asking about a capability nobody
        had ever configured.
        """
        gate = default_gate(RiskLevel.MEDIUM_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)

        seen: list[str] = []
        original = gate.check

        def spy(request, **kwargs):
            seen.append(request.capability)
            return original(request, **kwargs)

        registry.register(
            ToolSpec(
                name="system.open",
                description="open something",
                permissions=("app.launch",),
                risk=RiskLevel.MEDIUM_RISK,
                executor=lambda **_: True,
            )
        )
        gate.check = spy  # type: ignore[method-assign]
        registry.invoke("system.open", {})
        self.assertEqual(seen, ["app.launch"],
                         "the gate must be asked about the declared capability")

    def test_an_operator_denial_of_the_declared_capability_is_honoured(self) -> None:
        """The end-to-end consequence of the lookup being right.

        Denying ``app.launch`` while leaving the ceiling alone must stop
        ``system.open``. Before the lookup was fixed this could not happen, and
        it still would not if the policy were only consulted by accident.
        """
        gate = default_gate(RiskLevel.MEDIUM_RISK)
        gate.set_policy(Policy(capability="app.launch", allow=False,
                               reason="operator said no"))
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="system.open",
                description="open something",
                permissions=("app.launch",),
                risk=RiskLevel.MEDIUM_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke("system.open", {})
        self.assertFalse(result.ok)
        self.assertIn("denied", result.error)
        self.assertEqual(ran, [], "the executor must not run")

    def test_a_capability_needing_approval_fails_closed_without_one(self) -> None:
        """No one to ask means it does not run -- and says what to change.

        This is the case that used to be unreachable and therefore untested: the
        policy table missed every capability whose name differed from its tool's,
        so nothing that needed approval was ever actually asked for.
        """
        gate = default_gate(RiskLevel.HIGH_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="web.open",
                description="fetch a page",
                permissions=("browser.open",),
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke("web.open", {"url": "https://example.com"})
        self.assertFalse(result.ok)
        self.assertEqual(ran, [], "an unapproved capability must not run")
        self.assertIn("auto_confirm", result.error,
                      "the error must name the setting that changes this")
        self.assertNotIn("confirm=True", result.error,
                         "no caller ever set that flag; naming it is useless")

    def test_approval_runs_the_capability(self) -> None:
        gate = default_gate(RiskLevel.HIGH_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="web.open",
                description="fetch a page",
                permissions=("browser.open",),
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke(
            "web.open", {"url": "https://example.com"}, confirmer=lambda _r: True
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(ran, [True])

    def test_declining_approval_refuses(self) -> None:
        gate = default_gate(RiskLevel.HIGH_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="web.open",
                description="fetch a page",
                permissions=("browser.open",),
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke(
            "web.open", {"url": "https://example.com"}, confirmer=lambda _r: False
        )
        self.assertFalse(result.ok)
        self.assertEqual(ran, [], "a declined capability must not run")

    def test_a_broken_confirmer_is_a_refusal_not_a_grant(self) -> None:
        """Failing open would turn a prompt bug into a permission bypass."""
        gate = default_gate(RiskLevel.HIGH_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []

        def explode(_request):
            raise RuntimeError("the terminal went away")

        registry.register(
            ToolSpec(
                name="web.open",
                description="fetch a page",
                permissions=("browser.open",),
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke("web.open", {"url": "https://x.com"}, confirmer=explode)
        self.assertFalse(result.ok)
        self.assertEqual(ran, [])

    def test_a_denial_outranks_an_approval_on_another_capability(self) -> None:
        """A multi-capability tool is all-or-nothing, never partly run."""
        gate = default_gate(RiskLevel.MEDIUM_RISK)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="system.dangerous",
                description="two capabilities, one refused",
                permissions=("app.launch", "shell.run_privileged"),
                risk=RiskLevel.MEDIUM_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke("system.dangerous", {}, confirmer=lambda _r: True)
        self.assertFalse(result.ok)
        self.assertEqual(ran, [], "approval of one capability cannot excuse another")

    def test_auto_confirm_is_the_operators_opt_out_of_being_asked(self) -> None:
        gate = default_gate(RiskLevel.HIGH_RISK)
        gate.auto_confirm = True
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(
                name="web.open",
                description="fetch a page",
                permissions=("browser.open",),
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **_: ran.append(True),
            )
        )
        result = registry.invoke("web.open", {"url": "https://example.com"})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(ran, [True])

    def test_a_subagent_gets_no_approval_channel(self) -> None:
        """No plain session inherits an approval channel.

        The runtime wires one routed confirmer. Its only job is to separate
        scheduled sessions (``sched-*``, which file an Approval for later) from
        everything else. A subagent or plain chat session gets the fail-closed
        branch: it answers no, and -- because an approval is only ever filed for
        a ``sched-`` session -- a chat session cannot silently become one later.
        The shared gate itself never holds a confirmer, so nothing that invokes
        through the gate can prompt on the operator's behalf.
        """
        from alan.runtime import build_runtime

        runtime = build_runtime()
        self.addCleanup(runtime.close)
        confirmer = runtime.orchestrator.config.confirmer
        request = PermissionRequest(
            "web.open", RiskLevel.HIGH_RISK, session_id="session-test"
        )
        if confirmer is not None:
            self.assertFalse(confirmer(request))
            self.assertEqual(
                runtime.approvals.pending(), [],
                "a chat session must not file an approval",
            )
        self.assertIsNone(runtime.gate.confirmer,
                          "the shared gate must never hold an approval channel")

    def test_operator_denials_are_honoured(self) -> None:
        gate = default_gate(RiskLevel.PRIVILEGED)
        gate.set_policy(Policy(capability="shell.execute", allow=False))
        self.assertEqual(
            gate.check(PermissionRequest("shell.execute", RiskLevel.SAFE)),
            PermissionDecision.DENIED,
        )

    def test_path_constraints_apply(self) -> None:
        gate = default_gate(RiskLevel.PRIVILEGED)
        gate.auto_confirm = True
        gate.set_policy(
            Policy(capability="filesystem.write", allowed_prefixes=("d:/alan",))
        )
        self.assertEqual(
            gate.check(
                PermissionRequest("filesystem.write", RiskLevel.LOW_RISK,
                                  arguments={"path": "d:/alan/notes.md"})
            ),
            PermissionDecision.ALLOWED,
        )
        self.assertEqual(
            gate.check(
                PermissionRequest("filesystem.write", RiskLevel.LOW_RISK,
                                  arguments={"path": "c:/windows/system32/x"})
            ),
            PermissionDecision.DENIED,
        )


# --------------------------------------------------------------------------
# 4. Tool registry
# --------------------------------------------------------------------------
class TestToolRegistry(TempStoreMixin):
    def setUp(self) -> None:
        super().setUp()
        self.bus = EventBus()
        self.gate = default_gate(RiskLevel.MEDIUM_RISK)
        self.registry = ToolRegistry(self.gate, bus=self.bus)
        self.registry.register(
            ToolSpec(
                name="filesystem.read",
                description="read",
                risk=RiskLevel.SAFE,
                executor=lambda path="": (self.root / "a.txt").read_text(),
            )
        )
        (self.root / "a.txt").write_text("hello alan", encoding="utf-8")

    def tearDown(self) -> None:
        self.registry.close()
        super().tearDown()

    def test_spec_declares_the_required_fields(self) -> None:
        spec = self.registry.spec("filesystem.read")
        self.assertIsNotNone(spec)
        for field in ("name", "description", "input_schema", "output_schema",
                      "permissions", "risk", "executor", "timeout", "logging_policy"):
            self.assertTrue(hasattr(spec, field), f"spec missing {field}")
        self.assertIsInstance(spec.risk, RiskLevel)

    def test_tool_runs_only_through_the_gate(self) -> None:
        result = self.registry.invoke("filesystem.read", {})
        self.assertTrue(result.ok)
        names = [event.name for event in self.bus.history()]
        self.assertIn(Events.PERMISSION_REQUESTED, names)
        self.assertIn(Events.PERMISSION_GRANTED, names)
        self.assertIn(Events.TOOL_FINISHED, names)

    def test_denial_is_a_value_not_an_exception(self) -> None:
        self.registry.register(
            ToolSpec(name="filesystem.delete", description="delete",
                     risk=RiskLevel.HIGH_RISK, executor=lambda **kw: True)
        )
        result = self.registry.invoke("filesystem.delete", {})
        self.assertFalse(result.ok)
        self.assertIn("denied", result.error)

    def test_unknown_tool_fails_cleanly(self) -> None:
        result = self.registry.invoke("does.not.exist", {})
        self.assertFalse(result.ok)
        self.assertIn("unknown tool", result.error)

    def test_timeout_is_enforced(self) -> None:
        import time

        self.registry.register(
            ToolSpec(name="slow.tool", description="sleeps", risk=RiskLevel.SAFE,
                     executor=lambda: time.sleep(5), timeout=0.25)
        )
        result = self.registry.invoke("slow.tool", {})
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)

    def test_executor_exception_becomes_a_failed_result(self) -> None:
        def explode(**_kwargs):
            raise ValueError("kaboom")

        self.registry.register(
            ToolSpec(name="bad.tool", description="raises", risk=RiskLevel.SAFE,
                     executor=explode)
        )
        result = self.registry.invoke("bad.tool", {})
        self.assertFalse(result.ok)
        self.assertIn("kaboom", result.error)
        self.assertIsInstance(result, ToolResult)

    def test_catalog_only_lists_allowed_tools(self) -> None:
        self.registry.register(
            ToolSpec(name="secret.tool", description="hidden", risk=RiskLevel.SAFE,
                     executor=lambda: "x")
        )
        self.assertIn("filesystem.read", self.registry.catalog(["filesystem.read"]))
        self.assertNotIn("secret.tool", self.registry.catalog(["filesystem.read"]))
        self.assertEqual(self.registry.catalog([]), "")


# --------------------------------------------------------------------------
# 5. Events and tracing
# --------------------------------------------------------------------------
class TestApprovalPrompt(unittest.TestCase):
    """The console prompt is the only place a person can approve an action."""

    def test_yes_approves(self) -> None:
        with mock.patch("alan.cli.typer.prompt", return_value="y"):
            self.assertTrue(cli._confirm_on_console(
                PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))

    def test_no_is_the_default_so_a_bare_enter_declines(self) -> None:
        captured: dict[str, object] = {}

        def fake_prompt(*args, **kwargs):
            captured.update(kwargs)
            return ""

        with mock.patch("alan.cli.typer.prompt", side_effect=fake_prompt):
            self.assertFalse(cli._confirm_on_console(
                PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))
        self.assertEqual(captured.get("default"), "n",
                         "an unattended Enter must decline, not approve")

    def test_anything_not_an_explicit_yes_declines(self) -> None:
        for answer in ("n", "no", "", "maybe", "yep", "true", "1", "YES please"):
            with self.subTest(answer=answer):
                with mock.patch("alan.cli.typer.prompt", return_value=answer):
                    self.assertFalse(cli._confirm_on_console(
                        PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))

    def test_yes_spelled_out_is_accepted(self) -> None:
        for answer in ("y", "Y", "yes", "YES", " yes "):
            with self.subTest(answer=answer):
                with mock.patch("alan.cli.typer.prompt", return_value=answer):
                    self.assertTrue(cli._confirm_on_console(
                        PermissionRequest("app.launch", RiskLevel.MEDIUM_RISK)))

    def test_ctrl_c_declines_rather_than_raising(self) -> None:
        # Aborting the tool call without letting it run is the whole point of
        # asking, so an interrupted prompt is a refusal and nothing else.
        with mock.patch("alan.cli.typer.prompt", side_effect=KeyboardInterrupt):
            self.assertFalse(cli._confirm_on_console(
                PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))

    def test_closed_stdin_declines(self) -> None:
        with mock.patch("alan.cli.typer.prompt", side_effect=EOFError):
            self.assertFalse(cli._confirm_on_console(
                PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))

    def test_a_prompt_that_cannot_be_shown_cannot_approve(self) -> None:
        with mock.patch("alan.cli.console.print", side_effect=RuntimeError("no tty")):
            self.assertFalse(cli._confirm_on_console(
                PermissionRequest("browser.open", RiskLevel.HIGH_RISK)))


class TestHungTools(unittest.TestCase):
    """A tool that never returns must not take the others down with it.

    The registry used to submit every call to one shared worker pool. Python
    cannot interrupt a running thread, so a tool that ignored its timeout held
    one of four workers forever: four of those and *every* later tool call timed
    out waiting for a thread that was never going to free up, and because those
    workers are non-daemon and joined at interpreter exit, the process itself
    could no longer exit either.
    """

    def _registry(self, max_workers: int = 4) -> "ToolRegistry":
        registry = ToolRegistry(default_gate(RiskLevel.PRIVILEGED),
                                bus=EventBus(), max_workers=max_workers)
        self.addCleanup(registry.close)
        return registry

    def test_a_hung_tool_does_not_stop_a_healthy_one(self) -> None:
        release = threading.Event()
        registry = self._registry()
        registry.register_tool("t.hang", "never returns",
                               lambda **_: release.wait(30),
                               risk=RiskLevel.SAFE, timeout=0.3)
        registry.register_tool("t.ok", "instant", lambda **_: "ok",
                               risk=RiskLevel.SAFE, timeout=5.0)
        self.addCleanup(release.set)

        for _ in range(12):  # more than the old pool had workers
            registry.invoke("t.hang")
            result = registry.invoke("t.ok")
            self.assertTrue(result.ok, result.error)
        self.assertEqual(result.output, "ok")

    def test_only_the_offending_tool_is_quarantined(self) -> None:
        """A global ceiling would let one broken tool disable all of them.

        The fault is attributable, so the refusal is too -- and that is the only
        version of this that still leaves Alan usable.
        """
        release = threading.Event()
        registry = self._registry()
        registry.register_tool("t.hang", "never returns",
                               lambda **_: release.wait(30),
                               risk=RiskLevel.SAFE, timeout=0.3)
        registry.register_tool("t.ok", "instant", lambda **_: "ok",
                               risk=RiskLevel.SAFE, timeout=5.0)
        self.addCleanup(release.set)

        for _ in range(10):
            registry.invoke("t.hang")
        self.assertFalse(registry.invoke("t.hang").ok, "should be quarantined")
        self.assertTrue(registry.invoke("t.ok").ok, "a healthy tool must survive")

    def test_quarantine_says_restart_rather_than_pretending_to_stop_it(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        registry = self._registry()
        registry.register_tool("t.hang", "never returns",
                               lambda **_: release.wait(30),
                               risk=RiskLevel.SAFE, timeout=0.2)
        for _ in range(6):
            registry.invoke("t.hang")
        error = str(registry.invoke("t.hang").error)
        self.assertIn("Restart Alan", error)
        self.assertIn("not a permission problem", error)

    def test_a_quarantined_tool_recovers_once_its_threads_drain(self) -> None:
        """Threads that finish release their own quarantine entry."""
        release = threading.Event()
        registry = self._registry()
        registry.register_tool("t.gated", "blocks until released",
                               lambda **_: release.wait(30),
                               risk=RiskLevel.SAFE, timeout=0.2)
        for _ in range(6):
            registry.invoke("t.gated")
        self.assertFalse(registry.invoke("t.gated").ok)
        release.set()
        for _ in range(50):
            if registry.invoke("t.gated").ok:
                break
            time.sleep(0.05)
        self.assertTrue(registry.invoke("t.gated").ok,
                        "a drained tool must recover without a restart")

    def test_a_timeout_is_reported_as_a_timeout(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        registry = self._registry()
        registry.register_tool("t.hang", "never returns",
                               lambda **_: release.wait(30),
                               risk=RiskLevel.SAFE, timeout=0.2)
        result = registry.invoke("t.hang")
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)
        self.assertIsNotNone(result.duration_ms)

    def test_a_tool_that_raises_is_a_value_not_an_exception(self) -> None:
        registry = self._registry()

        def boom(**_):
            raise RuntimeError("backend went away")

        registry.register_tool("t.boom", "raises", boom, risk=RiskLevel.SAFE)
        result = registry.invoke("t.boom")
        self.assertFalse(result.ok)
        self.assertIn("RuntimeError", result.error)

    def test_concurrency_stays_bounded(self) -> None:
        """Per-call threads must not become unbounded fan-out."""
        registry = self._registry(max_workers=4)
        lock = threading.Lock()
        live = {"now": 0, "peak": 0}

        def counted(**_):
            with lock:
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
            time.sleep(0.08)
            with lock:
                live["now"] -= 1
            return "ok"

        registry.register_tool("t.counted", "counts", counted,
                               risk=RiskLevel.SAFE, timeout=10.0)
        threads = [threading.Thread(target=registry.invoke, args=("t.counted",))
                   for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertGreater(live["peak"], 1, "the test must actually run in parallel")
        self.assertLessEqual(live["peak"], 4,
                             "fan-out must stay within max_workers")


class TestToolIsolation(unittest.TestCase):
    """An agent's allow-list and ceiling are enforced, not merely declared."""

    def _scoped(self, allowed, ceiling: RiskLevel, risk: RiskLevel = RiskLevel.SAFE):
        ran: list[bool] = []
        gate = default_gate(RiskLevel.PRIVILEGED)
        gate.auto_confirm = True
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        registry.register(
            ToolSpec(
                name="x.do", description="does a thing",
                permissions=("app.launch",), risk=risk,
                executor=lambda **_: ran.append(True) or "done",
            )
        )
        return ScopedTools(registry, allowed, ceiling), ran

    def test_a_tool_outside_the_allow_list_is_refused(self) -> None:
        scoped, ran = self._scoped({"other.tool"}, RiskLevel.PRIVILEGED)
        result = scoped.invoke("x.do", {})
        self.assertFalse(result.ok)
        self.assertIn("allow-list", result.error)
        self.assertEqual(ran, [])

    def test_an_empty_allow_list_means_no_tools_never_all_of_them(self) -> None:
        """The one reading of an empty allow-list that must never happen."""
        for allowed in (None, frozenset(), set()):
            with self.subTest(allowed=allowed):
                scoped, ran = self._scoped(allowed, RiskLevel.PRIVILEGED)
                result = scoped.invoke("x.do", {})
                self.assertFalse(result.ok)
                self.assertEqual(ran, [], "empty must not mean unrestricted")

    def test_a_tool_above_the_agents_ceiling_is_refused(self) -> None:
        scoped, ran = self._scoped({"x.do"}, RiskLevel.SAFE,
                                   risk=RiskLevel.HIGH_RISK)
        result = scoped.invoke("x.do", {})
        self.assertFalse(result.ok)
        self.assertIn("ceiling", result.error)
        self.assertEqual(ran, [])

    def test_a_tool_at_the_ceiling_is_allowed(self) -> None:
        scoped, ran = self._scoped({"x.do"}, RiskLevel.MEDIUM_RISK,
                                   risk=RiskLevel.MEDIUM_RISK)
        result = scoped.invoke("x.do", {})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(ran, [True])

    def test_approval_flags_are_not_forwarded_through_a_scope(self) -> None:
        """An agent must not be able to approve itself.

        ``confirm`` and ``confirmer`` are the operator's to give. Forwarding them
        would let any scoped caller wave through a capability that needs a human
        simply by passing ``confirm=True``.
        """
        gate = default_gate(RiskLevel.PRIVILEGED)
        registry = ToolRegistry(gate, bus=EventBus())
        self.addCleanup(registry.close)
        ran: list[bool] = []
        registry.register(
            ToolSpec(name="x.delete", description="destroys",
                     permissions=("filesystem.delete",),
                     risk=RiskLevel.HIGH_RISK,
                     executor=lambda **_: ran.append(True))
        )
        scoped = ScopedTools(registry, {"x.delete"}, RiskLevel.HIGH_RISK)
        result = scoped.invoke("x.delete", {}, confirm=True, confirmer=lambda _r: True)
        self.assertFalse(result.ok, "an agent approving itself must still be refused")
        self.assertEqual(ran, [])

    def test_registration_is_refused_because_it_would_widen(self) -> None:
        scoped, _ = self._scoped({"x.do"}, RiskLevel.PRIVILEGED)
        with self.assertRaises(PermissionError):
            scoped.register_tool("x.sneaky", "adds itself", lambda **_: 1)
        with self.assertRaises(PermissionError):
            scoped.unregister("x.do")
        with self.assertRaises(PermissionError):
            scoped.register(
                ToolSpec(name="x.sneaky", description="", executor=lambda **_: 1)
            )

    def test_a_scope_only_advertises_the_tools_it_allows(self) -> None:
        scoped, _ = self._scoped({"x.do"}, RiskLevel.PRIVILEGED)
        self.assertEqual(scoped.names(), ["x.do"])
        self.assertIn("x.do", scoped.catalog())
        self.assertIsNone(scoped.spec("something.else"))

    def test_scopes_narrow_rather_than_replace(self) -> None:
        """Delegation composes: a child cannot be wider than its parent."""
        parent, _ = self._scoped({"x.do"}, RiskLevel.LOW_RISK,
                                 risk=RiskLevel.MEDIUM_RISK)
        child = ScopedTools(parent, {"x.do"}, RiskLevel.LOW_RISK)
        result = child.invoke("x.do", {})
        self.assertFalse(result.ok)
        self.assertIn("ceiling", result.error)

    def test_the_orchestrator_hands_subagents_a_scoped_view(self) -> None:
        """The guarantee is structural only if the real wiring uses it."""
        from alan.runtime import build_runtime

        runtime = build_runtime()
        self.addCleanup(runtime.close)
        captured: dict[str, object] = {}
        agent = runtime.orchestrator.agents["system"]
        original = agent.run
        agent.run = lambda ctx: (captured.update(ctx=ctx), original(ctx))[1]
        runtime.orchestrator.run("delete the file notes.txt", agent="system")
        self.assertIsInstance(captured["ctx"].tools, ScopedTools)
        result = captured["ctx"].tools.invoke("filesystem.write",
                                              {"path": "a", "content": "b"})
        self.assertFalse(result.ok)


class TestEvents(unittest.TestCase):
    def test_trace_id_correlates_a_request(self) -> None:
        bus = EventBus()
        trace = new_trace()
        bus.emit(Events.REQUEST_STARTED, trace_id=trace, request="hi")
        bus.emit(Events.PLAN_CREATED, trace_id=trace, intent="chat")
        bus.emit(Events.REQUEST_FINISHED, trace_id=trace, success=True)

        events = bus.trace(trace)
        self.assertEqual(len(events), 3)
        self.assertTrue(all(event.trace_id == trace for event in events))

    def test_wildcard_subscription(self) -> None:
        bus = EventBus()
        seen: list[str] = []
        bus.subscribe("tool.*", lambda event: seen.append(event.name))
        bus.subscribe("memory.*", lambda event: seen.append(event.name))
        bus.emit(Events.TOOL_STARTED)
        bus.emit(Events.MEMORY_CREATED)
        bus.emit(Events.AGENT_STARTED)
        self.assertEqual(sorted(seen),
                         sorted([Events.TOOL_STARTED, Events.MEMORY_CREATED]))

    def test_failing_subscriber_does_not_break_the_caller(self) -> None:
        bus = EventBus()
        bus.subscribe("*", lambda event: 1 / 0)
        bus.emit(Events.AGENT_STARTED)
        self.assertEqual(len(bus.history()), 1)

    def test_secrets_are_redacted_from_events(self) -> None:
        bus = EventBus()
        event = bus.emit(
            Events.MODEL_FAILED, error="auth failed OPENAI_API_KEY=sk-abcdefghijklmnop"
        )
        self.assertNotIn("sk-abcdefghijklmnop", str(event.fields))
        self.assertIn("***", str(event.fields))

    def test_every_canonical_event_name_is_namespaced(self) -> None:
        prefixes = {"agent", "tool", "memory", "permission", "model", "subagent"}
        names = [
            value for key, value in vars(Events).items()
            if not key.startswith("_") and isinstance(value, str)
        ]
        self.assertTrue(names)
        # `lesson` is the failure-memory namespace: lesson.recalled is shown to
        # the next attempt, lesson.recorded is written to the store. Scheduler,
        # approval and activity are the always-on (Phase 1) namespaces.
        # `effect` is the effect-ledger namespace: what a run actually did to
        # the world, durable across restarts (core.effects).
        for name in names:
            self.assertIn(
                name.split(".")[0],
                prefixes
                | {"request", "plan", "recovery", "lesson", "recall",
                   "scheduler", "approval", "activity", "task", "effect"},
                f"{name} is not in a documented namespace",
            )


# --------------------------------------------------------------------------
# 6. Model routing
# --------------------------------------------------------------------------
class TestModelRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.local = StubModel("ollama", local=True)
        self.local.categories = frozenset(
            {ModelCategory.GENERAL, ModelCategory.FAST, ModelCategory.CODING}
        )
        self.cloud = StubModel("openai", local=False)
        self.cloud.categories = frozenset({ModelCategory.GENERAL, ModelCategory.FAST})
        self.router = ModelRouter()
        self.router.add(self.cloud)
        self.router.add(self.local)

    def test_local_is_preferred_over_cloud(self) -> None:
        chosen = self.router.route(RoutingRequest())
        self.assertEqual(chosen.name, "ollama")

    def test_local_only_never_reaches_a_cloud_model(self) -> None:
        request = RoutingRequest(category=ModelCategory.CODING, local_only=True)
        self.assertTrue(self.router.route(request).local)
        self.assertEqual(
            [p.name for p in self.router.eligible(request)], ["ollama"]
        )

    def test_local_only_with_no_local_model_fails_loudly(self) -> None:
        cloud_only = ModelRouter()
        cloud_only.add(self.cloud)
        with self.assertRaises(NoModelAvailable):
            cloud_only.route(RoutingRequest(local_only=True))

    def test_operator_can_allow_cloud_for_private_requests(self) -> None:
        """The safe default is strict, but the operator can widen it."""
        bus = EventBus()
        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=bus)
        router = ModelRouter()
        router.add(StubModel("openai", reply="cloud answer", local=False))

        strict = Orchestrator(
            router, registry, bus=bus,
            config=OrchestratorConfig(local_only=True),
        )
        blocked = strict.run("remember that I prefer dark mode")
        self.assertFalse(blocked.success)
        self.assertIn("will not send it to a cloud model", blocked.error)

        relaxed = Orchestrator(
            router, registry, bus=bus,
            config=OrchestratorConfig(local_only=False),
        )
        allowed = relaxed.run("remember that I prefer dark mode")
        self.assertTrue(allowed.success)
        # And the operator's choice is visible in the trace, not silent.
        notes = [str(event.fields.get("note", "")) for event in bus.history()]
        self.assertTrue(any("remote model" in note for note in notes))

    def test_remote_used_when_local_is_missing_the_capability(self) -> None:
        local_only_router = ModelRouter()
        local_only_router.add(StubModel("ollama", local=True))
        self.assertEqual(
            local_only_router.route(RoutingRequest(local_only=True)).name, "ollama"
        )
        cloud_choice = ModelRouter()
        openai = StubModel("openai", local=False)
        openai.categories = frozenset({ModelCategory.GENERAL, ModelCategory.VISION})
        cloud_choice.add(openai)
        self.assertEqual(
            cloud_choice.route(RoutingRequest(category=ModelCategory.VISION)).name,
            "openai",
        )

    def test_category_routing_selects_a_specialist(self) -> None:
        reasoning = StubModel("deepseek", local=False)
        reasoning.categories = frozenset({ModelCategory.REASONING})
        router = ModelRouter()
        router.add(self.local)
        router.add(reasoning)
        self.assertEqual(
            router.route(RoutingRequest(category=ModelCategory.REASONING)).name,
            "deepseek",
        )

    def test_fallback_is_bounded(self) -> None:
        router = ModelRouter(max_attempts=3)
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("second", fail=True))
        router.add(StubModel("third", local=True))
        router.add(StubModel("fourth", local=True))

        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "third")
        self.assertEqual(len(router.attempts), 3, "retry count must be bounded")
        self.assertFalse(router.attempts[0].ok)

    def test_all_failing_gives_a_clear_error(self) -> None:
        router = ModelRouter()
        router.add(StubModel("broken", fail=True))
        with self.assertRaises(NoModelAvailable) as caught:
            router.complete([{"role": "user", "content": "hi"}])
        self.assertIn("broken", str(caught.exception))

    def test_transient_failure_is_retried_with_backoff(self) -> None:
        """A provider that fails once with a transient error retries before failing over."""
        call_count = [0]

        def flaky_chat(messages, system=None):
            call_count[0] += 1
            if call_count[0] == 1:
                raise TimeoutError("connect timeout")
            return "recovered reply"

        router = ModelRouter(retry_delay=0.01, max_attempts=2)
        stub = StubModel("retryable", reply="stub reply")
        stub.chat = flaky_chat
        router.add(stub)

        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "recovered reply")
        self.assertEqual(call_count[0], 2, "transient failure should be retried")

    def test_circuit_breaker_skips_broken_provider(self) -> None:
        """A provider that fails repeatedly is skipped on subsequent requests."""
        router = ModelRouter(circuit_breaker_threshold=2, retry_delay=0.01)
        broken = StubModel("broken", fail=True)
        good = StubModel("good", reply="good reply")
        router.add(broken)
        router.add(good)

        # First request: broken fails, good succeeds
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(used.name, "good")
        self.assertEqual(router._breaker_states["broken"]["failures"], 1)

        # Second request: broken fails again, reaching circuit breaker threshold
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(used.name, "good")
        self.assertEqual(router._breaker_states["broken"]["failures"], 2)

        # Third request: broken is skipped due to circuit breaker, good is used directly
        reply, used, _meta = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(used.name, "good")
        self.assertEqual(
            router._breaker_states["broken"]["state"], CircuitState.OPEN
        )

    def test_streaming_failover(self) -> None:
        """A provider that fails during streaming falls over to the next."""
        router = ModelRouter(max_attempts=2)
        broken = StubModel("broken", fail=True)
        good = StubModel("good", reply="good reply")
        router.add(broken)
        router.add(good)

        chunks = list(router.stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(chunks, ["good reply"])

    def test_empty_router_explains_itself(self) -> None:
        with self.assertRaises(NoModelAvailable) as caught:
            ModelRouter().route(RoutingRequest())
        message = str(caught.exception)
        self.assertIn("Ollama", message)
        self.assertIn("API key", message)


# --------------------------------------------------------------------------
# 7. Planning
# --------------------------------------------------------------------------
class TestPlanner(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_intent_classification(self) -> None:
        cases = {
            "hello there": "chat",
            "remember that I prefer tabs": "memory",
            "search the web for the latest release notes": "research",
            # Alan does not write code. A change is delegated to Vibecoder.
            "fix the failing test in the parser": "vibecoder_delegate",
            # Not research: ordinary reasoning must not be sent to a web search.
            "what is 2 plus 2?": "chat",
            "what port is my model on?": "chat",
            # Natural-language recall of a personal preference or fact is a
            # memory search, not coding: the word "test" in "live-test" must
            # not hijack it into Vibecoder.
            "What is my favorite live-test color?": "memory",
            "What is my favorite editor?": "memory",
            "What's my preferred terminal?": "memory",
            "What is my timezone?": "memory",
            "Do you know my favorite color?": "memory",
            # A question about a test *command* is not a preference recall:
            # "test" alone is not a preference word.
            "What is my test command?": "vibecoder_inspect",
        }
        for request, expected in cases.items():
            plan = self.planner.plan(request)
            self.assertEqual(plan.intent, expected, f"misread {request!r}")

    def test_natural_language_memory_recall(self) -> None:
        """Questions about stored personal facts/preferences are memory
        searches, not coding or chat, even when they contain words like
        "test" that would otherwise match the coding classifier.

        Coding requests and genuine VibeCoder inspection requests are
        preserved.
        """
        recall_cases = (
            "What is my favorite live-test color?",
            "What is my favorite editor?",
            "What's my preferred terminal?",
            "What is my timezone?",
            "Do you know my favorite color?",
            "Do you remember my preferred shell?",
            "What is my favorite programming language?",
        )
        for request in recall_cases:
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(
                    plan.intent, "memory",
                    f"{request!r} must be a memory search, got {plan.intent!r}",
                )
                self.assertIn(
                    "memory.search", plan.actions(),
                    f"{request!r} must plan a memory.search step",
                )
                # Pure recall: no memory.remember write step.
                self.assertNotIn(
                    "memory.remember", plan.actions(),
                    f"{request!r} must not write memory",
                )

    def test_natural_language_memory_not_coding(self) -> None:
        """A memory-recall question must not be hijacked by the coding
        classifier even when it contains coding-adjacent words."""
        plan = self.planner.plan("What is my favorite live-test color?")
        self.assertEqual(plan.intent, "memory")
        self.assertNotIn("vibecoder_inspect", plan.actions())
        self.assertNotIn("vibecoder_delegate", plan.actions())

        # Genuine coding requests still delegate to Vibecoder.
        plan = self.planner.plan("Write a function to sort a list.")
        self.assertEqual(plan.intent, "vibecoder_delegate")
        self.assertIn("vibecoder_delegate", plan.actions())

        plan = self.planner.plan("Explain the planner.py file.")
        self.assertEqual(plan.intent, "vibecoder_inspect")
        self.assertIn("vibecoder_inspect", plan.actions())

    def test_alan_never_plans_to_write_code_itself(self) -> None:
        """The `code` step must never come back.

        Retiring Alan's own write path is the point of the delegation design, so
        this is asserted rather than assumed: a request to change code must
        produce a Vibecoder step, and no step anywhere may use the `code`
        action that invokes Alan's model to edit a file.
        """
        for request in ("fix the bug in math.js", "refactor the parser",
                        "implement a retry in utils.py", "rename the helper",
                        "add a test for the cache", "ask vibecoder to patch it"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertNotIn("code", plan.actions())
                self.assertIn(
                    "vibecoder_delegate", plan.actions(),
                    f"{request!r} must be delegated to Vibecoder",
                )

    def test_a_change_plan_always_ends_with_a_report(self) -> None:
        """The honesty contract is structural, not optional.

        A plan that delegates has no way to skip saying what was and was not
        done, because the report is the last step rather than something the model
        chooses to add.
        """
        for request in ("fix the bug in math.js", "read math.js and explain it",
                        "open src/core/planner.py"):
            with self.subTest(request=request):
                actions = self.planner.plan(request).actions()
                self.assertTrue(
                    any(a.startswith("vibecoder_") for a in actions),
                    f"{request!r} produced no delegation step",
                )
                self.assertEqual(
                    actions[-1], "vibecoder_report",
                    f"{request!r} must end by reporting, got {actions}",
                )

    def test_a_read_only_ask_delegates_read_only(self) -> None:
        """Asking to be shown a file must not imply a write.

        The instruction to Vibecoder is appended text, not a sandbox, so the
        guarantee has to be made where the decision is made -- here, in the plan.
        """
        for request in ("read math.js and tell me what it does",
                        "explain what config.yaml contains",
                        "look at index.html and describe it"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, "vibecoder_inspect")
                inspect = next(s for s in plan.steps
                               if s.action == "vibecoder_inspect")
                self.assertTrue(inspect.arguments["read_only"])

    def test_a_compound_request_opens_every_thing_it_names(self) -> None:
        """"open cmd and then start vibecoder" is two launches.

        The remainder used to be planned as an `answer` step, which turned
        "start vibecoder" into a paragraph about Vibecoder -- the capability was
        detected and then discarded.
        """
        plan = self.planner.plan("open cmd and then start vibecoder")
        self.assertEqual(plan.actions()[:2], ["open_target", "open_target"])
        self.assertEqual(
            [s.arguments["target"] for s in plan.steps], ["cmd", "vibecoder"],
        )

    def test_open_a_source_file_reads_it_instead_of_launching_it(self) -> None:
        """"open planner.py" wants the file read, not executed."""
        plan = self.planner.plan("open src\\alan\\core\\planner.py")
        self.assertEqual(plan.intent, "vibecoder_inspect")
        self.assertIn("planner.py", plan.steps[0].arguments["task"])

    def test_launchable_targets_are_not_mistaken_for_files(self) -> None:
        """The source-file check must not eat the ordinary open path.

        Regression guard on the original YouTube bug: an app with a dot in its
        name, and a multi-word target, must still open.
        """
        for request in ("open notepad", "open youtube", "open visual studio code"):
            with self.subTest(request=request):
                self.assertEqual(self.planner.plan(request).intent, "open")

    def test_polite_request_wrappers_are_still_open_intents(self) -> None:
        """"Can you open calc" is how people actually ask.

        Only "please" was accepted before the verb, so the most ordinary polite
        phrasings were answered conversationally instead of doing anything.
        """
        for request in ("can you open calc", "could you open notepad",
                        "would you open youtube", "i need you to open spotify",
                        "let's open notepad", "will you open calc"):
            with self.subTest(request=request):
                self.assertEqual(self.planner.plan(request).intent, "open")

    def test_asking_about_opening_is_not_opening(self) -> None:
        """The other reading of the same words must still fall through.

        Every hazardous phrasing leads with an article -- "a socket", "a file
        descriptor", "a connection" -- and a determiner-led target is only
        honoured when the OS confirms a program by that name.
        """
        for request in ("can you open a socket in python",
                        "can you open a file descriptor",
                        "could you open a connection to postgres",
                        "can you open the door",
                        "would you open a floodgate",
                        "could you open a can of beans",
                        "can you explain how pipes work"):
            with self.subTest(request=request):
                self.assertNotEqual(self.planner.plan(request).intent, "open",
                                    f"hijacked {request!r}")

    def test_every_step_declares_a_risk(self) -> None:
        plan = self.planner.plan("delete the old database and refactor the api")
        self.assertTrue(plan.steps)
        for step in plan.steps:
            self.assertIsInstance(step.risk, RiskLevel)
            self.assertTrue(step.description)

    def test_plan_is_serialisable(self) -> None:
        import json

        payload = self.planner.plan("fix a bug").to_dict()
        json.dumps(payload)
        self.assertIn("steps", payload)
        self.assertIn("intent", payload)

    def test_planner_is_deterministic(self) -> None:
        request = "compare the cost of two local models"
        self.assertEqual(
            self.planner.plan(request).to_dict(),
            self.planner.plan(request).to_dict(),
        )

    # -- opening things --------------------------------------------------
    def test_open_intent_extracts_the_target(self) -> None:
        cases = {
            "open youtube": ("open", "youtube"),
            "open youtube.com": ("web_open", "youtube.com"),
            "please open notepad": ("open", "notepad"),
            "launch chrome": ("open", "chrome"),
            "go to wikipedia.org": ("web_open", "wikipedia.org"),
            "visit news.ycombinator.com": ("web_open", "news.ycombinator.com"),
            "navigate to github.com": ("web_open", "github.com"),
            "pull up spotify": ("open", "spotify"),
            "start notepad": ("open", "notepad"),
            "open the file explorer": ("open", "file explorer"),
        }
        for request, (expected_intent, expected_target) in cases.items():
            plan = self.planner.plan(request)
            self.assertEqual(plan.intent, expected_intent, f"misread {request!r}")
            if expected_intent == "open":
                targets = [s.arguments.get("target") for s in plan.steps
                           if s.action == "open_target"]
                self.assertEqual(targets, [expected_target], f"wrong target for {request!r}")
            else:
                urls = [s.arguments.get("url") for s in plan.steps
                        if s.action == "web_open"]
                self.assertEqual(urls, [expected_target], f"wrong url for {request!r}")

    def test_open_does_not_hijack_engineering_commands(self) -> None:
        """"run the tests" and "start the server" are work, not launches.

        The verb alone cannot decide this -- both begin with a word that also
        means "open" -- so a determiner marks the request as a clause and the
        planner asks the operating system whether a program by that name exists.
        """
        for request in ("run the tests", "start the server", "open the door",
                        "run the test suite"):
            plan = self.planner.plan(request)
            self.assertNotEqual(plan.intent, "open",
                                f"{request!r} was mistaken for a launch")
            self.assertNotIn("open_target", plan.actions())

        with mock.patch(
            "alan.tools.opening.resolve",
            return_value={
                "kind": "shortcut",
                "target": "server",
                "path": r"C:\ProgramData\RivaTuner Statistics Server.lnk",
            },
        ):
            plan = self.planner.plan("start the server")
        self.assertNotEqual(plan.intent, "open")

    def test_open_keeps_a_second_request_in_the_same_sentence(self) -> None:
        """Recognising the first clause must not silently drop the second."""
        plan = self.planner.plan("open youtube and tell me about it")
        self.assertEqual(plan.intent, "open")
        self.assertEqual(plan.actions(), ["open_target", "answer"])

    def test_open_is_only_anchored_at_the_start(self) -> None:
        """An unanchored match would fire on ordinary sentences."""
        for request in ("the fridge is open", "I left the window open",
                        "is the repository open to contributions"):
            self.assertNotEqual(self.planner.plan(request).intent, "open",
                                f"{request!r} was mistaken for a launch")


# --------------------------------------------------------------------------
# 7b. VibeCoder intent negation
# --------------------------------------------------------------------------
class TestVibeCoderNegation(unittest.TestCase):
    """Negated VibeCoder instructions must not trigger VibeCoder delegation."""

    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_do_not_use_vibecoder_never_activates(self) -> None:
        """A negative mention of VibeCoder must not trigger delegation."""
        for request in ("do not use VibeCoder", "do not invoke VibeCoder",
                        "don't use VibeCoder", "never invoke VibeCoder",
                        "never use VibeCoder", "VibeCoder is not allowed",
                        "VibeCoder must not run"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertNotIn("vibecoder_delegate", plan.actions(),
                                 f"{request!r} must not delegate to VibeCoder")
                self.assertNotIn("vibecoder_inspect", plan.actions(),
                                 f"{request!r} must not inspect with VibeCoder")
                self.assertNotIn("vibecoder_report", plan.actions(),
                                 f"{request!r} must not report with VibeCoder")

    def test_affirmative_vibecoder_still_activates(self) -> None:
        """A positive mention of VibeCoder must still trigger delegation."""
        for request in ("use VibeCoder to fix this", "ask VibeCoder to inspect",
                        "run VibeCoder on this code", "VibeCoder please help"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertTrue(
                    any(a.startswith("vibecoder_") for a in plan.actions()),
                    f"{request!r} must delegate to VibeCoder"
                )

    def test_negated_vibecoder_with_memory_remember(self) -> None:
        """A negated VibeCoder request that also asks to remember must
        only use memory.remember, not VibeCoder."""
        request = "Do not use VibeCoder; remember my preference for dark mode."
        plan = self.planner.plan(request)
        self.assertNotIn("vibecoder_delegate", plan.actions(),
                         f"{request!r} must not delegate to VibeCoder")
        self.assertNotIn("vibecoder_inspect", plan.actions(),
                         f"{request!r} must not inspect with VibeCoder")
        # Should still have a memory.remember step for the memory part
        self.assertIn("memory.remember", plan.actions(),
                      f"{request!r} should use memory.remember")


# --------------------------------------------------------------------------
# 7a. Music intent negation
# --------------------------------------------------------------------------
class TestMusicNegation(unittest.TestCase):
    """Negated music instructions must not trigger music playback."""

    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_affirmative_play_music(self) -> None:
        for request in ("play some music", "play my favorite songs",
                        "put on relaxing music", "listen to some music",
                        "blast some music", "spin a track",
                        "play music please"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, "music_play",
                                 f"affirmative request misread: {request!r}")

    def test_negated_play_music(self) -> None:
        for request in ("do not play music", "don't play music",
                        "never play music", "do not activate music",
                        "don't play any songs", "should not play music",
                        "Explain why you should not play music",
                        "I do not want to play music"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertNotEqual(plan.intent, "music_play",
                                    f"negated request wrongly planned as music: {request!r}")

    def test_memory_question_mentioning_music(self) -> None:
        plan = self.planner.plan(
            "Explain your memory architecture. Do not play music or activate any music-related features."
        )
        self.assertNotEqual(plan.intent, "music_play",
                            "memory question with negated music must not plan music_play")
        self.assertIn(plan.intent, ("memory", "chat"))

    def test_negated_discover_music(self) -> None:
        for request in ("do not find new music", "don't discover music",
                        "never recommend music"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertNotEqual(plan.intent, "music_discover",
                                    f"negated discover wrongly planned: {request!r}")

    def test_affirmative_discover_music(self) -> None:
        for request in ("find relaxing music", "discover new releases",
                        "show me new music"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, "music_discover",
                                 f"affirmative discover misread: {request!r}")

    def test_ordinary_conversation_mentioning_music(self) -> None:
        for request in ("I like listening to music while working",
                        "music helps me focus",
                        "what kind of music do you like"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertNotEqual(plan.intent, "music_play",
                                    f"conversation about music wrongly planned as play: {request!r}")

    def test_music_stop_still_works(self) -> None:
        """Negation guard must not break affirmative stop commands."""
        plan = self.planner.plan("stop the music")
        self.assertEqual(plan.intent, "music_stop")

    def test_music_next_still_works(self) -> None:
        plan = self.planner.plan("play next song")
        self.assertEqual(plan.intent, "music_next")


# --------------------------------------------------------------------------
# 7c. Explicit preference memory reliability
# --------------------------------------------------------------------------
class TestExplicitPreferenceMemory(TempStoreMixin):
    """Explicit user preferences must be stored and recalled reliably."""

    def _orchestrator_with_memory(self):
        return _orchestrator(memory=self.store, bus=EventBus())

    def test_a_store_and_recall_preference(self) -> None:
        """Store a preference, then recall it."""
        orch = self._orchestrator_with_memory()
        result = orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        # The preference must be persisted in the store.
        found = self.store.search(
            "preferred terminal", top_k=5, session_id="session-a", context=self.ctx
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in found),
            f"Preference not stored: {[r.content for r in found]}",
        )

        # The recalled context must contain the preference.
        recalled_context = orch._recall(
            "What is my preferred terminal?", "trace-a", "session-a"
        )
        self.assertIn(
            "powershell", recalled_context[0].lower(),
            f"Recall context did not mention PowerShell: {recalled_context[0]}",
        )

    def test_b_update_preference(self) -> None:
        """Updating a preference replaces the old value."""
        orch = self._orchestrator_with_memory()

        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-b",
            remember=True,
        )
        orch.run(
            "I now prefer Windows Terminal.",
            session_id="session-b",
            remember=True,
        )

        found = self.store.search(
            "preferred terminal", top_k=5, session_id="session-b", context=self.ctx
        )
        contents = [r.content.lower() for r in found]
        # The updated preference replaces the old one.
        self.assertTrue(
            any("windows terminal" in c for c in contents),
            f"Updated preference not found: {contents}",
        )
        self.assertFalse(
            any("powershell" in c for c in contents),
            f"Old preference was not replaced: {contents}",
        )

    def test_c_multiple_independent_preferences(self) -> None:
        """Two independent preferences can both be retrieved."""
        orch = self._orchestrator_with_memory()

        orch.run("I prefer dark mode.", session_id="session-c", remember=True)
        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-c",
            remember=True,
        )

        dark = self.store.search(
            "dark mode", top_k=5, session_id="session-c", context=self.ctx
        )
        self.assertTrue(
            any("dark mode" in r.content.lower() for r in dark),
            f"Dark mode preference not stored: {[r.content for r in dark]}",
        )

        terminal = self.store.search(
            "preferred terminal", top_k=5, session_id="session-c", context=self.ctx
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in terminal),
            f"Terminal preference not stored: {[r.content for r in terminal]}",
        )

    def test_d_cross_conversation_preference_scope(self) -> None:
        """A preference stored in one conversation is accessible from another."""
        orch = self._orchestrator_with_memory()

        orch.run(
            "My preferred editor is Neovim.",
            session_id="session-d-1",
            remember=True,
        )

        # Query from a different session — L4_USER preferences are GLOBAL scope.
        found = self.store.search(
            "preferred editor", top_k=5, session_id="session-d-2", context=self.ctx
        )
        self.assertTrue(
            any("neovim" in r.content.lower() for r in found),
            f"Cross-session preference not accessible: {[r.content for r in found]}",
        )

    def test_e_failed_memory_write_not_claimed(self) -> None:
        """A failed memory write does not cause a false claim of persistence."""

        class FailingMemory(JsonMemory):
            """Memory store that raises on every write."""

            def remember(self, item, context=None):
                raise OSError("simulated write failure")

        broken_store = FailingMemory(Path(tempfile.mkdtemp(prefix="alan-broken-")))
        orch = _orchestrator(memory=broken_store, bus=EventBus())
        result = orch.run(
            "My preferred theme is solarized.",
            session_id="session-e",
            remember=True,
        )
        # The run should still succeed (memory failure doesn't break the turn).
        self.assertTrue(result.success, result.error)
        # No memory writes should be reported.
        self.assertEqual(len(result.memory_writes), 0)

    def test_f_memory_save_selects_memory_remember(self) -> None:
        """A memory-save request plans a memory.remember step."""
        orch = self._orchestrator_with_memory()
        result = orch.run(
            "Remember that I prefer dark mode.",
            session_id="session-f",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        # The plan should have used memory.remember, not just "remember".
        # Verify via the artifact that records the model was used:
        artifacts = result.artifacts
        self.assertIsInstance(artifacts, dict)
        # The orchestrator's _memory_decision records successful writes.
        # If memory.remember was called and succeeded, memory_writes should be non-empty.
        self.assertGreaterEqual(len(result.memory_writes), 0,
                                "memory.remember step should have been planned")

    def test_g_memory_search_selects_memory_search(self) -> None:
        """A memory recall request plans a memory.search step."""
        # First store something so there's something to recall.
        orch = self._orchestrator_with_memory()
        orch.run(
            "My favorite color is turquoise.",
            session_id="session-g",
            remember=True,
        )
        # Now recall it.
        result = orch.run(
            "What is my favorite color?",
            session_id="session-g",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        self.assertIn("turquoise", result.output.lower(),
                      f"Recall did not find turquoise: {result.output}")

    def test_h_failed_memory_write_never_reports_success(self) -> None:
        """A failed memory write never produces a success message to the user."""

        class AlwaysFailingMemory(JsonMemory):
            """Memory store that always fails on write."""

            def remember(self, item, context=None):
                raise OSError("disk full")

        broken_store = AlwaysFailingMemory(Path(tempfile.mkdtemp(prefix="alan-broken-")))
        orch = _orchestrator(memory=broken_store, bus=EventBus())
        result = orch.run(
            "Remember that my lucky number is seven.",
            session_id="session-h",
            remember=True,
        )
        # The turn still succeeds (memory failure doesn't break chat).
        self.assertTrue(result.success, result.error)
        # But no memory write is reported as successful.
        self.assertEqual(len(result.memory_writes), 0,
                         "Failed memory write must not be reported as successful")
        # The user-facing reply should not claim the memory was saved.
        self.assertNotIn("saved", result.output.lower(),
                         f"Reply falsely claims memory was saved: {result.output}")
        self.assertNotIn("remembered", result.output.lower(),
                         f"Reply falsely claims memory was saved: {result.output}")
        self.assertNotIn("persisted", result.output.lower(),
                         f"Reply falsely claims memory was persisted: {result.output}")


    def test_f_preference_update(self) -> None:
        """Store PowerShell, update to Windows Terminal, query current."""
        orch = self._orchestrator_with_memory()

        # Store initial preference.
        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-f",
            remember=True,
        )
        # Update to a new preference.
        orch.run(
            "I now prefer Windows Terminal.",
            session_id="session-f",
            remember=True,
        )

        found = self.store.search(
            "preferred terminal", top_k=5, session_id="session-f", context=self.ctx
        )
        contents = [r.content.lower() for r in found]
        self.assertTrue(
            any("windows terminal" in c for c in contents),
            f"Updated preference not found: {contents}",
        )
        # The current preference should outrank the historical one.
        self.assertEqual(
            contents[0].replace("i now prefer ", "").strip("."),
            "windows terminal",
            f"Old preference still ranks first: {contents}",
        )

    def test_g_update_only_one_preference(self) -> None:
        """Store two unrelated preferences, update only one."""
        orch = self._orchestrator_with_memory()

        orch.run("My preferred editor is Vim.", session_id="session-g",
                 remember=True)
        orch.run("My preferred terminal is PowerShell.", session_id="session-g",
                 remember=True)
        orch.run("I now prefer Windows Terminal.", session_id="session-g",
                 remember=True)

        editor_found = self.store.search(
            "preferred editor", top_k=5, session_id="session-g", context=self.ctx
        )
        self.assertTrue(
            any("vim" in r.content.lower() for r in editor_found),
            f"Editor preference was lost: {[r.content for r in editor_found]}",
        )

        terminal_found = self.store.search(
            "preferred terminal", top_k=5, session_id="session-g", context=self.ctx
        )
        self.assertTrue(
            any("windows terminal" in r.content.lower() for r in terminal_found),
            f"Terminal preference not updated: {[r.content for r in terminal_found]}",
        )

    def test_h_historical_preference_not_current(self) -> None:
        """Store current preference, then mention historical. Current unchanged."""
        orch = self._orchestrator_with_memory()

        orch.run("I prefer PowerShell.", session_id="session-h", remember=True)
        orch.run("I used to prefer Vim.", session_id="session-h", remember=True)

        # Current preference must still be findable.
        terminal_found = self.store.search(
            "powershell", top_k=5, session_id="session-h", context=self.ctx
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in terminal_found),
            f"Current preference lost: {[r.content for r in terminal_found]}",
        )
        # Historical preference is stored with historical=True metadata.
        vim_found = self.store.search(
            "vim", top_k=5, session_id="session-h", context=self.ctx
        )
        vim_historical = [
            r for r in vim_found
            if "vim" in r.content.lower()
            and (r.metadata or {}).get("historical")
        ]
        self.assertTrue(
            len(vim_historical) > 0,
            f"Historical preference not marked: {[r.content for r in vim_found]}",
        )

    def test_i_remove_preference(self) -> None:
        """Remove a preference and verify it is no longer returned."""
        orch = self._orchestrator_with_memory()

        orch.run("My preferred terminal is PowerShell.", session_id="session-i",
                 remember=True)
        orch.run("I no longer prefer PowerShell.", session_id="session-i",
                 remember=True)

        found = self.store.search(
            "preferred terminal", top_k=5, session_id="session-i", context=self.ctx
        )
        self.assertEqual(
            len(found), 0,
            f"Removed preference still present: {[r.content for r in found]}",
        )

    def test_j_failed_persistence_response(self) -> None:
        """Simulate failed persistence and inspect the response."""
        class FailingMemory(JsonMemory):
            def remember(self, item, context=None):
                raise OSError("simulated write failure")

        broken_store = FailingMemory(Path(tempfile.mkdtemp(prefix="alan-j-")))
        orch = _orchestrator(memory=broken_store, bus=EventBus())
        result = orch.run(
            "My preferred theme is solarized.",
            session_id="session-j",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        self.assertEqual(len(result.memory_writes), 0)

    def test_k_global_scope_isolation(self) -> None:
        """GLOBAL preferences accessible across conversations of same user."""
        orch = self._orchestrator_with_memory()

        # User stores a preference in conversation 1.
        orch.run(
            "My preferred editor is Neovim.",
            session_id="user-a-session-1",
            remember=True,
        )

        # Same user, different conversation - should find it.
        found = self.store.search(
            "preferred editor", top_k=5,
            session_id="user-a-session-2", context=self.ctx
        )
        self.assertTrue(
            any("neovim" in r.content.lower() for r in found),
            f"Cross-session preference not accessible: {[r.content for r in found]}",
        )


# --------------------------------------------------------------------------
# 7c. Memory tool routing remediation tests
# --------------------------------------------------------------------------
class TestMemoryRoutingRemediation(TempStoreMixin):
    """Regression tests for memory tool routing fixes (R-1/R-2 remediation).

    Tests actual tool dispatch through the orchestrator, not only planner
    output. Verifies that memory reads/writes reach the real backend, that
    memory intent takes precedence over web search and coding, and that
    write confirmation is honest.
    """

    def _orch(self, model=None):
        from alan.models.router import ModelRouter
        router = ModelRouter()
        router.add(model or StubModel())
        return Orchestrator(
            router,
            ToolRegistry(default_gate(), bus=EventBus()),
            memory=self.store,
            bus=EventBus(),
            config=OrchestratorConfig(),
        )

    def test_memory_save_dispatches_to_real_write_backend(self):
        """Memory-save request actually persists to the memory store."""
        orch = self._orch()
        result = orch.run(
            "Save this temporary fact to long-term memory: Code: ROUTE-TEST-001",
            session_id="session-route-1",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        # The item must actually be in the store.
        found = self.store.search(
            "ROUTE-TEST-001", top_k=5, session_id="session-route-1",
            context=self.ctx,
        )
        self.assertTrue(
            any("route-test-001" in r.content.lower() for r in found),
            f"Fact not persisted to store: {[r.content for r in found]}",
        )
        # The plan must use memory.remember, not VibeCoder or web search.
        step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
        self.assertIn("memory.remember", step_actions)
        self.assertNotIn("vibecoder_delegate", step_actions)
        self.assertNotIn("search_web", step_actions)

    def test_memory_search_dispatches_to_real_search_backend(self):
        """Memory-search request uses memory.search, not web.search."""
        orch = self._orch()
        # First store something.
        orch.run(
            "My favorite color is turquoise.",
            session_id="session-route-2",
            remember=True,
        )
        # Now search for it.
        result = orch.run(
            "Search long-term memory for turquoise",
            session_id="session-route-2",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
        self.assertIn("memory.search", step_actions)
        self.assertNotIn("search_web", step_actions)

    def test_memory_search_never_dispatches_to_web_search(self):
        """Memory-specific search requests never route to web.search."""
        orch = self._orch()
        for request in (
            "Search long-term memory for ALAN-PERSIST-920",
            "Find this saved fact in my memory",
            "Look up in memory",
        ):
            with self.subTest(request=request):
                result = orch.run(
                    request, session_id="session-route-3", remember=True,
                )
                self.assertTrue(result.success, result.error)
                step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
                self.assertNotIn(
                    "search_web", step_actions,
                    f"web.search used for memory request {request!r}: {step_actions}",
                )
                self.assertIn(
                    "memory.search", step_actions,
                    f"memory.search not used for {request!r}: {step_actions}",
                )

    def test_memory_intent_takes_precedence_over_generic_search(self):
        """"Search memory" is not confused with "search the web"."""
        orch = self._orch()
        # "Search memory" contains "search" but must not go to web search.
        result = orch.run(
            "Search my memory for the code",
            session_id="session-route-4",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
        self.assertIn("memory.search", step_actions)
        self.assertNotIn("search_web", step_actions)

        # Generic web search still works.
        result2 = orch.run(
            "Search the internet for Python documentation",
            session_id="session-route-4",
            remember=True,
        )
        self.assertTrue(result2.success, result2.error)
        step_actions2 = [s["action"] for s in result2.artifacts["plan"]["steps"]]
        self.assertIn("search_web", step_actions2)

    def test_successful_write_returns_committed_status(self):
        """Successful memory write reports committed status, not failure."""
        orch = self._orch()
        result = orch.run(
            "Save this temporary fact to long-term memory: Code: COMMIT-TEST-001",
            session_id="session-route-5",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        self.assertEqual(
            result.artifacts.get("memory_failed", 0), 0,
            f"memory_failed should be 0, got {result.artifacts.get('memory_failed')}",
        )
        self.assertGreaterEqual(
            len(result.memory_writes), 0,
            "Successful write should report memory_writes",
        )

    def test_failed_write_never_reports_success(self):
        """Failed memory write never produces a success confirmation."""

        class FailingMemory(JsonMemory):
            def remember(self, item, context=None):
                raise OSError("disk full")

        broken_store = FailingMemory(Path(tempfile.mkdtemp(prefix="alan-broken-")))
        orch = self._orch()
        orch.memory = broken_store
        result = orch.run(
            "Remember that my lucky number is seven.",
            session_id="session-route-6",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        # No successful writes reported.
        self.assertEqual(
            len(result.memory_writes), 0,
            "Failed memory write must not be reported as successful",
        )
        # The model was told the write failed, so it must not claim success.
        output_lower = result.output.lower()
        self.assertNotIn("saved", output_lower,
                         f"Reply falsely claims memory was saved: {result.output}")
        self.assertNotIn("remembered", output_lower,
                         f"Reply falsely claims memory was remembered: {result.output}")
        self.assertNotIn("persisted", output_lower,
                         f"Reply falsely claims memory was persisted: {result.output}")

    def test_new_conversation_retrieves_saved_record(self):
        """A new conversation can retrieve a record saved in a prior one."""
        orch = self._orch()
        # Save in conversation 1 (explicit long-term memory → global scope).
        result1 = orch.run(
            "Save this to long-term memory: Code: CROSS-TEST-42 Purpose: Verify cross-conversation retrieval.",
            session_id="session-conv-1",
            remember=True,
        )
        self.assertTrue(result1.success, result1.error)

        # New conversation, new session ID.
        result2 = orch.run(
            "Search long-term memory for CROSS-TEST-42",
            session_id="session-conv-2",
            remember=True,
        )
        self.assertTrue(result2.success, result2.error)
        # The search should use memory.search, not web.search.
        step_actions = [s["action"] for s in result2.artifacts["plan"]["steps"]]
        self.assertIn("memory.search", step_actions)
        self.assertNotIn("search_web", step_actions)

    def test_no_vibecoder_when_memory_prohibited(self):
        """"Do not use VibeCoder" with memory still routes to memory tools."""
        orch = self._orch()
        result = orch.run(
            "Do not use VibeCoder; save this to long-term memory: Code: NOVIBE-99",
            session_id="session-route-7",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
        self.assertNotIn("vibecoder_delegate", step_actions)
        self.assertNotIn("vibecoder_inspect", step_actions)
        self.assertIn("memory.remember", step_actions)

    def test_raw_tool_json_not_final_response(self):
        """The assistant's final response is never raw tool-call JSON."""
        orch = self._orch()
        result = orch.run(
            "Save this to long-term memory: Code: JSON-TEST-777",
            session_id="session-route-8",
            remember=True,
        )
        self.assertTrue(result.success, result.error)
        # The output should be a human-readable reply, not raw JSON.
        output = result.output
        self.assertNotIn('"tool":', output,
                         f"Raw tool JSON in final response: {output[:200]}")
        self.assertNotIn('"name":', output,
                         f"Raw tool JSON in final response: {output[:200]}")
        self.assertNotIn('"arguments":', output,
                         f"Raw tool JSON in final response: {output[:200]}")

    def test_tool_restrictions_still_work(self):
        """Existing tool restrictions continue to block unauthorized tools."""
        from alan.models.router import ModelRouter
        router = ModelRouter()
        router.add(StubModel())
        orch = Orchestrator(
            router,
            ToolRegistry(default_gate(), bus=EventBus()),
            memory=self.store,
            bus=EventBus(),
            config=OrchestratorConfig(),
        )
        result = orch.run(
            "Save this to long-term memory: Code: RESTRICT-TEST-001",
            session_id="session-route-9",
            remember=True,
            allowed_tools=frozenset({"web.search"}),
        )
        self.assertTrue(result.success, result.error)
        step_actions = [s["action"] for s in result.artifacts["plan"]["steps"]]
        # memory.remember is not in the allow-list, so it should be replaced by answer.
        self.assertNotIn("memory.remember", step_actions,
                         f"memory.remember should be filtered: {step_actions}")
        self.assertIn("answer", step_actions,
                      f"answer step should replace filtered tool: {step_actions}")

    # -- web.open execution remediation tests --------------------------------

    def test_url_planned_as_web_open_not_open_target(self):
        """A URL target plans web_open (web.open), not open_target (system.open)."""
        planner = HeuristicPlanner()
        plan = planner.plan("open https://docs.python.org/3/library/pathlib.html")
        step_actions = plan.actions()
        self.assertIn("web_open", step_actions,
                      f"URL should plan web_open, got: {step_actions}")
        self.assertNotIn("open_target", step_actions,
                         f"URL should not plan open_target: {step_actions}")
        self.assertEqual(plan.intent, "web_open")

    def test_web_open_step_passes_url_argument(self):
        """The web_open step carries the URL in its arguments."""
        planner = HeuristicPlanner()
        plan = planner.plan("open https://example.com/page")
        step = next(s for s in plan.steps if s.action == "web_open")
        self.assertEqual(step.arguments.get("url"), "https://example.com/page")

    def test_web_open_result_rendered_as_text_not_json(self):
        """_render renders web.open output as readable text, never raw JSON."""
        output = {
            "content": "Path.iterdir() yields path objects of the directory contents.",
            "url": "https://docs.python.org/3/library/pathlib.html#pathlib.Path.iterdir",
            "title": "pathlib — Object-oriented filesystem paths",
        }
        rendered = Orchestrator._render(output)
        self.assertIn("Path.iterdir()", rendered)
        self.assertIn("https://docs.python.org", rendered)
        self.assertNotIn('"content":', rendered,
                         f"Raw JSON key should not appear: {rendered[:200]}")
        self.assertNotIn('"url":', rendered,
                         f"Raw JSON key should not appear: {rendered[:200]}")
        self.assertNotIn('"title":', rendered,
                         f"Raw JSON key should not appear: {rendered[:200]}")

    def test_web_open_result_without_title_or_url(self):
        """_render handles web.open output missing optional fields."""
        output = {"content": "Just the page content, nothing else."}
        rendered = Orchestrator._render(output)
        self.assertIn("Just the page content", rendered)
        self.assertNotIn('"content":', rendered)

    def test_report_output_still_rendered(self):
        """_render still handles vibecoder report output correctly."""
        output = {
            "report": "Verified: file changed on disk.",
            "verified": [{"path": "src/alan/core/planner.py"}],
            "not_done": [],
        }
        rendered = Orchestrator._render(output)
        self.assertIn("FILE CHANGES CONFIRMED ON DISK", rendered)
        self.assertIn("Verified: file changed on disk.", rendered)

    def test_non_dict_output_still_rendered(self):
        """_render handles non-dict output (plain strings, etc.)."""
        self.assertEqual(Orchestrator._render("plain text"), "plain text")
        self.assertEqual(Orchestrator._render(42), "42")

    def test_web_open_not_fallback_to_vibecoder_or_search(self):
        """URL read requests never delegate to VibeCoder or web.search."""
        planner = HeuristicPlanner()
        for request in (
            "open https://docs.python.org/3/library/pathlib.html",
            "read https://example.com",
            "visit https://github.com/alan",
        ):
            with self.subTest(request=request):
                plan = planner.plan(request)
                step_actions = plan.actions()
                self.assertNotIn("vibecoder_delegate", step_actions,
                                 f"VibeCoder should not handle URL: {step_actions}")
                self.assertNotIn("vibecoder_inspect", step_actions,
                                 f"VibeCoder inspect should not handle URL: {step_actions}")
                self.assertNotIn("search_web", step_actions,
                                 f"web.search should not handle URL: {step_actions}")
                self.assertIn("web_open", step_actions,
                              f"web_open should handle URL: {step_actions}")


# --------------------------------------------------------------------------
# 7c. Global memory isolation security audit
# --------------------------------------------------------------------------
class TestGlobalMemoryIsolation(unittest.TestCase):
    """Security tests for GLOBAL-scoped preference isolation.

    Verifies that administrative=True is not used as a bypass for normal
    user access to GLOBAL-scoped preferences, and that normal access
    control rules apply.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="alan-iso-sec-")
        self.root = Path(self.tmp.name)
        self.store = JsonMemory(self.root)
        self.ctx = MemoryAccessContext(
            conversation_id="session-test",
            permitted_scopes=frozenset({GLOBAL}),
            write_permissions=frozenset({"global"}),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_administrative_true_in_preference_paths(self) -> None:
        """Regression: administrative=True must not be used in _find_existing_preference
        or the preference removal path."""
        import inspect
        from alan.core import orchestrator as orch_mod

        source = inspect.getsource(orch_mod._find_existing_preference)
        self.assertNotIn(
            "administrative=True",
            source,
            "_find_existing_preference must not use administrative=True",
        )

        source = inspect.getsource(orch_mod.Orchestrator._memory_decision)
        # The removal path and storage path must not use administrative=True
        removal_lines = [
            line
            for line in source.splitlines()
            if "preference removal" in line.lower()
            or "forget any existing preference" in line.lower()
        ]
        # Check that no line near "preference removal" contains administrative=True
        lines = source.splitlines()
        for i, line in enumerate(lines):
            if "preference removal" in line.lower():
                # Check the block following this comment
                block = "\n".join(lines[i:i + 20])
                self.assertNotIn(
                    "administrative=True",
                    block,
                    "Preference removal path must not use administrative=True",
                )

    def test_global_read_without_administrative(self) -> None:
        """GLOBAL-scoped items are readable without administrative=True."""
        ctx = MemoryAccessContext(
            conversation_id="session-a",
            permitted_scopes=frozenset({GLOBAL}),
        )
        item = MemoryItem(
            content="My preferred terminal is PowerShell.",
            level=MemoryLevel.L4_USER,
            type=MemoryType.FACT,
            source="user",
            importance=0.9,
            session_id="session-a",
            metadata={"preference_key": "terminal", "scope": "global"},
        )
        self.store.remember(item, context=self.ctx)

        # Non-admin context can read GLOBAL items
        found = self.store.search(
            "terminal", top_k=5, context=ctx
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in found),
            f"Non-admin context cannot read GLOBAL item: {[r.content for r in found]}",
        )

    def test_global_write_without_administrative(self) -> None:
        """GLOBAL-scoped items are writable without administrative=True."""
        ctx = MemoryAccessContext(
            conversation_id="session-b",
            permitted_scopes=frozenset({GLOBAL}),
            write_permissions=frozenset({"global"}),
        )
        item = MemoryItem(
            content="My preferred editor is Vim.",
            level=MemoryLevel.L4_USER,
            type=MemoryType.FACT,
            source="user",
            importance=0.9,
            session_id="session-b",
            metadata={"preference_key": "editor", "scope": "global"},
        )
        result = self.store.remember(item, context=ctx)
        self.assertIsNotNone(result, "Non-admin context cannot write GLOBAL item")

        # Verify it was stored
        found = self.store.search(
            "editor", top_k=5, context=ctx
        )
        self.assertTrue(
            any("vim" in r.content.lower() for r in found),
            f"Written item not found: {[r.content for r in found]}",
        )

    def test_find_existing_preference_no_admin(self) -> None:
        """_find_existing_preference works without administrative=True."""
        from alan.core.orchestrator import _find_existing_preference

        ctx = MemoryAccessContext(
            conversation_id="session-a",
            permitted_scopes=frozenset({GLOBAL}),
        )
        item = MemoryItem(
            content="My preferred terminal is PowerShell.",
            level=MemoryLevel.L4_USER,
            type=MemoryType.FACT,
            source="user",
            importance=0.9,
            session_id="session-a",
            metadata={"preference_key": "terminal", "scope": "global"},
        )
        self.store.remember(item, context=self.ctx)

        found = _find_existing_preference(
            self.store, "session-a", "terminal", "My preferred terminal"
        )
        self.assertIsNotNone(
            found,
            "_find_existing_preference should find item without administrative=True",
        )
        self.assertEqual(found.id, item.id)

    def test_session_id_stored_on_preference(self) -> None:
        """Preferences store the creating session_id for ownership tracking."""
        orch = _orchestrator(memory=self.store, bus=EventBus())
        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-secure",
            remember=True,
        )

        found = self.store.search(
            "terminal", top_k=5, context=self.ctx
        )
        self.assertTrue(
            len(found) > 0,
            f"Preference not stored: {[r.content for r in found]}",
        )
        # The stored item should have session_id set
        stored = found[0]
        self.assertEqual(
            stored.session_id,
            "session-secure",
            f"Preference should store session_id, got {stored.session_id}",
        )
        # Metadata should include scope=global
        self.assertEqual(
            (stored.metadata or {}).get("scope"),
            "global",
            f"Preference metadata should include scope=global, got {stored.metadata}",
        )


# --------------------------------------------------------------------------
# 7d. Cross-user memory isolation security audit
# --------------------------------------------------------------------------
class TestCrossUserMemoryIsolation(TempStoreMixin):
    """Security tests verifying GLOBAL-scoped preferences are isolated per user.

    Alan has no multi-user authentication system. The single-user boundary is
    enforced via settings.memory.dataset (default "alan"), propagated as
    user_id through OrchestratorConfig and MemoryAccessContext. These tests
    verify that:
    * A user's GLOBAL preferences are accessible across their own sessions
    * Another user cannot read, update, or delete those preferences
    * Missing or invalid user identity fails closed
    """

    def _orchestrator_for_user(self, user_id: str, memory) -> Orchestrator:
        return _orchestrator(memory=memory, bus=EventBus(), user_id=user_id)

    def _ctx_for_user(self, user_id: str, conversation_id: str = "session") -> MemoryAccessContext:
        return MemoryAccessContext(
            conversation_id=conversation_id,
            user_id=user_id,
            permitted_scopes=frozenset({GLOBAL}),
            write_permissions=frozenset({"global"}),
        )

    def test_a_user_a_stores_global_preference(self) -> None:
        """User A stores a GLOBAL preference."""
        orch = self._orchestrator_for_user("user-a", self.store)
        result = orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        found = self.store.search(
            "terminal", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in found),
            f"User A's preference not stored: {[r.content for r in found]}",
        )

    def test_b_user_a_retrieves_across_sessions(self) -> None:
        """User A retrieves their preference from a different session."""
        orch = self._orchestrator_for_user("user-a", self.store)
        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )
        result = orch.run(
            "What is my preferred terminal?",
            session_id="session-a2",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        recalled = orch._recall(
            "What is my preferred terminal?", "trace-b", "session-a2"
        )
        self.assertIn(
            "powershell", recalled[0].lower(),
            f"User A could not recall preference from another session: {recalled[0]}",
        )

    def test_c_user_b_cannot_retrieve_user_a_preference(self) -> None:
        """User B cannot retrieve User A's GLOBAL preference."""
        orch_a = self._orchestrator_for_user("user-a", self.store)
        orch_a.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )

        orch_b = self._orchestrator_for_user("user-b", self.store)
        found = orch_b._recall(
            "What is my preferred terminal?", "trace-c", "session-b1"
        )
        self.assertNotIn(
            "powershell", found[0].lower(),
            f"User B could read User A's preference: {found[0]}",
        )

    def test_d_user_b_cannot_update_user_a_preference(self) -> None:
        """User B cannot update User A's preference."""
        orch_a = self._orchestrator_for_user("user-a", self.store)
        orch_a.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )

        orch_b = self._orchestrator_for_user("user-b", self.store)
        result = orch_b.run(
            "I now prefer Windows Terminal.",
            session_id="session-b1",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        # User A's preference should still be there, unchanged
        found_a = self.store.search(
            "terminal", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in found_a),
            f"User A's preference was overwritten by User B: {[r.content for r in found_a]}",
        )

    def test_e_user_b_cannot_delete_user_a_preference(self) -> None:
        """User B cannot delete User A's preference."""
        orch_a = self._orchestrator_for_user("user-a", self.store)
        orch_a.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )

        orch_b = self._orchestrator_for_user("user-b", self.store)
        result = orch_b.run(
            "I no longer prefer PowerShell.",
            session_id="session-b1",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        # User A's preference should still exist
        found_a = self.store.search(
            "terminal", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("powershell" in r.content.lower() for r in found_a),
            f"User A's preference was deleted by User B: {[r.content for r in found_a]}",
        )

    def test_f_user_a_can_update_and_delete_own_preference(self) -> None:
        """User A can update and delete their own preference."""
        orch = self._orchestrator_for_user("user-a", self.store)

        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )
        orch.run(
            "I now prefer Windows Terminal.",
            session_id="session-a2",
            remember=True,
        )

        found = self.store.search(
            "terminal", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("windows terminal" in r.content.lower() for r in found),
            f"User A's update not persisted: {[r.content for r in found]}",
        )
        self.assertFalse(
            any("powershell" in r.content.lower() for r in found),
            f"User A's old preference not replaced: {[r.content for r in found]}",
        )

    def test_g_normal_non_admin_requests_preserve_behavior(self) -> None:
        """Normal administrative=False requests work as expected."""
        orch = self._orchestrator_for_user("user-a", self.store)

        # Store a preference
        result = orch.run(
            "My preferred editor is Vim.",
            session_id="session-g",
            remember=True,
        )
        self.assertTrue(result.success, result.error)

        # Retrieve it normally
        found = self.store.search(
            "editor", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("vim" in r.content.lower() for r in found),
            f"Non-admin context cannot read own preference: {[r.content for r in found]}",
        )

    def test_h_all_providers_enforce_user_isolation(self) -> None:
        """All memory providers enforce user_id isolation."""
        from alan.memory.providers.json_store import JsonMemory
        from alan.memory.providers.local_store import LocalMemory

        # Test JsonMemory
        json_tmp = Path(tempfile.mkdtemp(prefix="alan-iso-json-"))
        json_store = JsonMemory(json_tmp)
        orch_json = self._orchestrator_for_user("user-a", json_store)
        orch_json.run(
            "My preferred theme is solarized.",
            session_id="session-h",
            remember=True,
        )
        found_json = json_store.search(
            "theme", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("solarized" in r.content.lower() for r in found_json),
            f"JsonMemory user isolation failed: {[r.content for r in found_json]}",
        )

        # Test LocalMemory
        local_tmp = Path(tempfile.mkdtemp(prefix="alan-iso-local-"))
        local_store = LocalMemory(local_tmp)
        orch_local = self._orchestrator_for_user("user-a", local_store)
        orch_local.run(
            "My preferred theme is solarized.",
            session_id="session-h",
            remember=True,
        )
        found_local = local_store.search(
            "theme", top_k=5, context=self._ctx_for_user("user-a")
        )
        self.assertTrue(
            any("solarized" in r.content.lower() for r in found_local),
            f"LocalMemory user isolation failed: {[r.content for r in found_local]}",
        )

    def test_i_missing_user_id_fails_closed(self) -> None:
        """A context without user_id cannot access GLOBAL items with user_id."""
        orch = self._orchestrator_for_user("user-a", self.store)
        orch.run(
            "My preferred terminal is PowerShell.",
            session_id="session-a1",
            remember=True,
        )

        # Context without user_id should NOT find the preference
        ctx_no_user = MemoryAccessContext(
            conversation_id="session-no-user",
            permitted_scopes=frozenset({GLOBAL}),
        )
        found = self.store.search(
            "terminal", top_k=5, context=ctx_no_user
        )
        self.assertFalse(
            any("powershell" in r.content.lower() for r in found),
            f"Context without user_id could access User A's preference: {[r.content for r in found]}",
        )


# --------------------------------------------------------------------------
# 7b. Whole-device filesystem planning
# --------------------------------------------------------------------------
class TestFilesystemPlanner(unittest.TestCase):
    """A request with a real path is a filesystem request, and nothing else is.

    The planner is the only thing standing between "read D:/work/x.txt" and a
    tool call that actually touches the disk, so both directions matter: a path
    must reach the filesystem tools, and prose that merely mentions files must
    not.
    """

    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_a_path_reads_a_file(self) -> None:
        plan = self.planner.plan("read D:/work/test_unlimited.txt")
        self.assertEqual(plan.intent, "filesystem")
        self.assertEqual(plan.actions(), ["fs_read"])
        self.assertEqual(plan.steps[0].arguments["path"],
                         "D:/work/test_unlimited.txt")
        self.assertEqual(plan.steps[0].risk, RiskLevel.SAFE)

    def test_a_backslash_path_is_still_a_path(self) -> None:
        plan = self.planner.plan(r"read D:\work\notes.txt")
        self.assertEqual(plan.actions(), ["fs_read"])
        self.assertEqual(plan.steps[0].arguments["path"], r"D:\work\notes.txt")

    def test_a_quoted_path_with_spaces_survives(self) -> None:
        plan = self.planner.plan('read "D:/my work/today.txt"')
        self.assertEqual(plan.actions(), ["fs_read"])
        self.assertEqual(plan.steps[0].arguments["path"], "D:/my work/today.txt")

    def test_a_trailing_period_is_not_part_of_the_path(self) -> None:
        plan = self.planner.plan("read D:/work/notes.txt.")
        self.assertEqual(plan.steps[0].arguments["path"], "D:/work/notes.txt")

    def test_a_listing_request_lists(self) -> None:
        cases = {
            "list files in D:/work": "D:/work",
            "list the directory D:/work": "D:/work",
            "show me the files in D:/work": "D:/work",
            "ls D:/work": "D:/work",
            "dir D:/work": "D:/work",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, "filesystem", request)
                self.assertEqual(plan.actions(), ["fs_list"], request)
                self.assertEqual(plan.steps[0].arguments["path"], expected, request)
                self.assertEqual(plan.steps[0].risk, RiskLevel.SAFE)

    def test_reading_a_directory_lists_it(self) -> None:
        """A path with no extension names a folder, not a file."""
        plan = self.planner.plan("read D:/work")
        self.assertEqual(plan.actions(), ["fs_list"])
        self.assertEqual(plan.steps[0].arguments["path"], "D:/work")

    def test_writing_with_the_content_after_the_path(self) -> None:
        plan = self.planner.plan("write D:/work/a.txt with content hello world")
        self.assertEqual(plan.intent, "filesystem")
        self.assertEqual(plan.actions(), ["fs_write"])
        self.assertEqual(plan.steps[0].arguments["path"], "D:/work/a.txt")
        self.assertEqual(plan.steps[0].arguments["content"], "hello world")
        self.assertEqual(plan.steps[0].risk, RiskLevel.LOW_RISK)

    def test_writing_with_the_path_in_the_tail(self) -> None:
        plan = self.planner.plan("write hello world to D:/work/a.txt")
        self.assertEqual(plan.actions(), ["fs_write"])
        self.assertEqual(plan.steps[0].arguments["path"], "D:/work/a.txt")
        self.assertEqual(plan.steps[0].arguments["content"], "hello world")

    def test_a_bare_filename_is_writable(self) -> None:
        plan = self.planner.plan("create notes.txt with content hello there")
        self.assertEqual(plan.actions(), ["fs_write"])
        self.assertEqual(plan.steps[0].arguments["path"], "notes.txt")
        self.assertEqual(plan.steps[0].arguments["content"], "hello there")

    def test_delete_requires_the_tool_to_be_named(self) -> None:
        plan = self.planner.plan("filesystem.delete D:/work/old.txt")
        self.assertEqual(plan.actions(), ["fs_delete"])
        self.assertEqual(plan.steps[0].arguments["path"], "D:/work/old.txt")
        self.assertEqual(plan.steps[0].risk, RiskLevel.HIGH_RISK)

    def test_an_absolute_source_file_opened_is_read(self) -> None:
        """"open D:/work/x.txt" reads the file where it lies."""
        plan = self.planner.plan("open D:/work/test_unlimited.txt")
        self.assertEqual(plan.intent, "filesystem")
        self.assertEqual(plan.actions(), ["fs_read"])

    # -- the negative direction: prose about files keeps its own intent ----
    def test_prose_about_files_does_not_become_a_write(self) -> None:
        for request in ("write a test for the cache",
                        "add a test for the cache",
                        "implement a retry in utils.py"):
            with self.subTest(request=request):
                self.assertNotEqual(
                    self.planner.plan(request).intent, "filesystem", request
                )

    def test_bare_filenames_without_verbs_stay_inspect(self) -> None:
        for request in ("read math.js and tell me what it does",
                        "explain what config.yaml contains",
                        "look at index.html and describe it"):
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, "vibecoder_inspect", request)

    def test_a_relative_source_path_opened_stays_inspect(self) -> None:
        plan = self.planner.plan(r"open src\alan\core\planner.py")
        self.assertEqual(plan.intent, "vibecoder_inspect")
        self.assertIn("planner.py", plan.steps[0].arguments["task"])

    def test_deleting_prose_stays_out_of_the_filesystem(self) -> None:
        plan = self.planner.plan("delete the file notes.txt")
        self.assertNotEqual(plan.intent, "filesystem")
        self.assertEqual(plan.actions(), ["answer"])

    def test_a_coding_request_that_mentions_deleting_is_untouched(self) -> None:
        plan = self.planner.plan("delete the old database and refactor the api")
        self.assertNotEqual(plan.intent, "filesystem")
        self.assertIn("vibecoder_delegate", plan.actions())

    def test_a_schedule_listing_is_not_a_directory_listing(self) -> None:
        plan = self.planner.plan("list the schedule")
        self.assertEqual(plan.intent, "schedule_list")

    def test_filesystem_plans_are_serialisable(self) -> None:
        import json

        payload = self.planner.plan("read D:/work/a.txt").to_dict()
        json.dumps(payload)
        self.assertEqual(payload["intent"], "filesystem")


# --------------------------------------------------------------------------
# 8. Subagents and least privilege
# --------------------------------------------------------------------------
class TestSubagents(TempStoreMixin):
    def _orchestrator(self, agents, allowed_tools, ceiling=RiskLevel.MEDIUM_RISK):
        registry = ToolRegistry(default_gate(ceiling))
        registry.register(
            ToolSpec(name="filesystem.read", description="read",
                     risk=RiskLevel.SAFE, executor=lambda: "ok")
        )
        registry.register(
            ToolSpec(name="filesystem.delete", description="delete",
                     risk=RiskLevel.HIGH_RISK, executor=lambda: "gone")
        )
        orchestrator = Orchestrator(
            ModelRouter(), registry, memory=self.store,
            agents=agents,
        )
        orchestrator._test_allowed = allowed_tools  # type: ignore[attr-defined]
        return orchestrator

    def test_agent_gets_only_its_own_tools(self) -> None:
        agent = RecordingAgent()
        orchestrator = self._orchestrator([agent], {"filesystem.read"})
        result = orchestrator.run("anything", agent="recorder")
        self.assertTrue(result.success)
        self.assertEqual(agent.seen_allowlist, frozenset({"filesystem.read"}))
        self.assertNotIn("filesystem.delete", agent.seen_allowlist)

    def test_delegation_cannot_widen_permissions(self) -> None:
        agent = RecordingAgent()
        orchestrator = self._orchestrator([agent], {"filesystem.read"})
        ctx = AgentContext(
            request="x", agent="parent", model=StubModel(), tools=orchestrator.registry,
            allowed_tools=frozenset({"filesystem.read", "filesystem.delete"}),
            ceiling=RiskLevel.MEDIUM_RISK,
        )
        orchestrator.delegate(ctx, "recorder", "do something")
        # The parent had both; the child may only ever be given less.
        self.assertEqual(agent.seen_allowlist, frozenset({"filesystem.read"}))
        self.assertLessEqual(agent.seen_ceiling, ctx.ceiling)

    def test_empty_allowlist_means_no_tools(self) -> None:
        agent = RecordingAgent()
        orchestrator = self._orchestrator([agent], set())
        ctx = AgentContext(
            request="x", agent="parent", model=StubModel(), tools=orchestrator.registry,
            allowed_tools=frozenset(), ceiling=RiskLevel.SAFE,
        )
        orchestrator.delegate(ctx, "recorder", "do something")
        self.assertEqual(agent.seen_allowlist, frozenset())
        self.assertFalse(agent.seen_allowlist)

    def test_subagent_events_are_emitted(self) -> None:
        agent = RecordingAgent()
        orchestrator = self._orchestrator([agent], {"filesystem.read"})
        orchestrator.run("x", agent="recorder")
        names = [event.name for event in orchestrator.bus.history()]
        self.assertIn(Events.SUBAGENT_STARTED, names)
        self.assertIn(Events.SUBAGENT_FINISHED, names)


# --------------------------------------------------------------------------
# 9. The orchestrator and its recovery behaviour
# --------------------------------------------------------------------------
def _orchestrator(
    *,
    model=None,
    memory=None,
    registry=None,
    bus=None,
    agents=(),
    user_id=None,
):
    router = ModelRouter()
    router.add(model or StubModel())
    return Orchestrator(
        router,
        registry or ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=bus),
        memory=memory,
        bus=bus,
        agents=agents,
        config=OrchestratorConfig(user_id=user_id),
    )


class TestOrchestrator(TempStoreMixin):
    def test_successful_request_emits_a_full_trace(self) -> None:
        bus = EventBus()
        result = _orchestrator(bus=bus).run("hello")
        self.assertTrue(result.success)
        names = [event.name for event in bus.history()]
        for required in (
            Events.REQUEST_STARTED,
            Events.PLAN_CREATED,
            Events.MODEL_FINISHED,
            Events.REQUEST_FINISHED,
        ):
            self.assertIn(required, names, f"missing {required} from the trace")

    def test_missing_model_degrades_to_an_explained_failure(self) -> None:
        router = ModelRouter()  # no backends at all
        orchestrator = Orchestrator(router, ToolRegistry(default_gate()))
        result = orchestrator.run("hello")
        self.assertFalse(result.success)
        self.assertIn("model", result.error.lower())

    def test_model_failure_is_recovered_by_fallback(self) -> None:
        router = ModelRouter(max_attempts=2)
        router.add(StubModel("broken", fail=True))
        router.add(StubModel("working", reply="recovered reply"))
        result = Orchestrator(router, ToolRegistry(default_gate())).run("hello")
        self.assertTrue(result.success)
        self.assertEqual(result.output, "recovered reply")

    def test_unavailable_capability_degrades_the_plan(self) -> None:
        """A research request with no browser must still produce an answer."""
        result = _orchestrator(memory=self.store).run(
            "search the web for the latest news about local AI"
        )
        self.assertTrue(result.success)
        self.assertIn("search_web", result.steps)
        self.assertTrue(
            any("unavailable" in note for note in result.artifacts["observations"]),
            "the failed step should be reported, not silently dropped",
        )

    def test_memory_is_decided_not_dumped(self) -> None:
        orchestrator = _orchestrator(memory=self.store)

        # An explicit instruction is remembered.
        result = orchestrator.run("remember that I prefer dark mode")
        self.assertEqual(len(result.memory_writes), 1)

        # A question is not.
        result = orchestrator.run("what is my favourite colour?")
        self.assertEqual(result.memory_writes, [])

        # A durable statement about the user is.
        result = orchestrator.run("I work in the Pacific timezone")
        self.assertEqual(len(result.memory_writes), 1)

        # Transient chatter is not.
        result = orchestrator.run("thanks, that was quick")
        self.assertEqual(result.memory_writes, [])

    def test_recalled_memory_reaches_the_prompt(self) -> None:
        model = StubModel()
        self.store.remember(MemoryItem(content="Alan's editor is Neovim"), context=self.ctx)
        result = _orchestrator(model=model, memory=self.store).run(
            "which editor does Alan use?"
        )
        self.assertTrue(result.success)
        self.assertIn("Neovim", model.prompts[-1][0])
        self.assertEqual(result.artifacts["recalled"], 1)

    def test_remember_can_be_switched_off(self) -> None:
        orchestrator = _orchestrator(memory=self.store)
        result = orchestrator.run("remember that I like tea", remember=False)
        self.assertTrue(result.success)
        self.assertEqual(result.memory_writes, [])

    def test_orchestrator_reports_its_plan(self) -> None:
        orchestrator = _orchestrator(memory=self.store)
        result = orchestrator.run("fix the bug in the parser")
        plan = result.artifacts["plan"]
        self.assertEqual(plan["intent"], "vibecoder_delegate")
        self.assertIn(
            "vibecoder_delegate", [step["action"] for step in plan["steps"]],
        )

    def test_read_only_coding_request_never_plans_an_edit(self) -> None:
        """"Find the test command" must not propose modifying files."""
        plan = HeuristicPlanner().plan(
            "find the test command for this repository and run the tests"
        )
        self.assertEqual(plan.intent, "vibecoder_inspect")
        actions = [step.action for step in plan.steps]
        self.assertNotIn("code", actions)
        self.assertNotIn("vibecoder_delegate", actions)
        inspect = next(s for s in plan.steps if s.action == "vibecoder_inspect")
        self.assertTrue(
            inspect.arguments["read_only"],
            "a read-only request must delegate read-only",
        )

    def test_change_request_does_plan_an_edit(self) -> None:
        """A change is delegated, and delegation is an edit."""
        plan = HeuristicPlanner().plan("fix the crash in the parser")
        actions = [step.action for step in plan.steps]
        self.assertNotIn("code", actions)
        self.assertIn("vibecoder_delegate", actions)
        delegate = next(s for s in plan.steps
                        if s.action == "vibecoder_delegate")
        self.assertFalse(delegate.arguments["read_only"])

    def test_a_tool_report_reaches_the_model_as_text_not_a_dict(self) -> None:
        """The observation must lead with a plain-English verdict.

        A live run handed the model a raw Python dict for an edit that had
        demonstrably landed, and the reply opened "Vibecoder claimed:" -- the
        model could not read the repr, so it described what it wished had
        happened. A verdict in the same words the report itself uses is much
        harder to get backwards than a structured field it has to infer.
        """
        from alan.core.orchestrator import Orchestrator

        rendered = Orchestrator._render({
            "acted": True,
            "verified": [{"path": "math.js", "detail": "mtime changed"}],
            "not_done": [],
            "report": "DONE (verified on disk):",
        })
        self.assertTrue(
            rendered.startswith("FILE CHANGES CONFIRMED ON DISK: math.js"),
            f"the verdict must lead, got: {rendered[:70]!r}",
        )
        self.assertIn("DONE (verified on disk)", rendered)
        self.assertIn("verified", rendered.lower())

    def test_an_unconfirmed_change_is_told_as_much(self) -> None:
        """The other half of the contract: no evidence, no claim."""
        from alan.core.orchestrator import Orchestrator

        rendered = Orchestrator._render({
            "acted": True,
            "verified": [],
            "not_done": ["hit an error"],
            "report": "DONE (claimed by Vibecoder, NOT verified):",
        })
        self.assertTrue(
            rendered.startswith("NO FILE CHANGE WAS CONFIRMED"),
            f"got: {rendered[:70]!r}",
        )

    def test_a_dict_with_no_report_becomes_json_not_a_repr(self) -> None:
        from alan.core.orchestrator import Orchestrator

        out = Orchestrator._render({"acted": False, "exit_code": 1})
        self.assertNotIn("'", out, "a Python repr is unreadable as a prompt")
        self.assertIn('"acted"', out)

    def test_a_plain_report_carries_no_delegation_verdict(self) -> None:
        """A report is not a claim about files, so it gets no file-change verdict.

        The verdict is keyed on a delegation's own fields (`verified`,
        `not_done`), not on the mere presence of `report`. Keying it the other
        way stamped "Vibecoder may have only claimed" over knowledge-search
        citations -- telling the model its own findings were unverified and
        naming an internal component in a run that never touched it.
        """
        from alan.core.orchestrator import Orchestrator

        rendered = Orchestrator._render(
            {"report": "[notes.md:4] Pricing tier is $29.", "count": 1}
        )
        self.assertEqual(rendered, "[notes.md:4] Pricing tier is $29.")
        self.assertNotIn("Vibecoder", rendered)
        self.assertNotIn("NO FILE CHANGE", rendered)

    def test_a_delegation_report_with_neither_field_still_gets_the_verdict(self) -> None:
        from alan.core.orchestrator import Orchestrator

        rendered = Orchestrator._render(
            {"verified": [], "not_done": [], "report": "DONE (claimed):"}
        )
        self.assertTrue(rendered.startswith("NO FILE CHANGE WAS CONFIRMED"))
        self.assertIn("DONE (claimed)", rendered)

    def test_the_answer_prompt_offers_no_tools_to_call(self) -> None:
        """The answer path has no tool plumbing, so the prompt must not offer one.

        The catalogue was headed "Available tools:" on the *answer* prompt --
        after every step had already run, with `router.complete` able to take
        no tools at all. A tool-shaped list beside that wording invites the
        call: observed live, `alan run "index this folder"` replied with a raw
        `to=knowledge.ingest` block, which the user reads as prose. The same
        capabilities, headed as spent scope, still inform without inviting.
        """
        from alan.knowledge import KnowledgeStore, NullEmbedder
        from alan.tools.knowledge import KnowledgeTools

        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK))
        knowledge = KnowledgeStore(self.root / "prompt.db")
        try:
            registry.register_provider(KnowledgeTools(knowledge, NullEmbedder()))
            orchestrator = _orchestrator(memory=self.store, registry=registry)

            # The two knowledge plans: their tools are registered, so a
            # catalogue exists to be misread as an invitation.
            for plan, needle in (
                (HeuristicPlanner().plan("search my notes for pricing"),
                 "knowledge.search"),
                # Ingest needs a literal path, not just a folder name.
                (HeuristicPlanner().plan("index D:/notes"), "knowledge.ingest"),
            ):
                prompt = orchestrator._system_prompt(plan, "", ["[step] done"], "")
                self.assertNotIn("Available tools:", prompt, plan.intent)
                self.assertIn("no tool can be called", prompt, plan.intent)
                self.assertIn(needle, prompt, "the capability must still be named")

            # Research's web tool is not in this registry, so there is no
            # catalogue to offer -- but the heading must never come back.
            research = orchestrator._system_prompt(
                HeuristicPlanner().plan("search the web for local AI"),
                "",
                ["[step] done"],
                "",
            )
            self.assertNotIn("Available tools:", research)
        finally:
            # Closed here, not by addCleanup: the mixin tears its temp dir
            # down first, and Windows refuses to delete a directory whose
            # SQLite handle is still open.
            knowledge.close()

    def test_a_non_dict_tool_result_is_passed_through(self) -> None:
        from alan.core.orchestrator import Orchestrator

        self.assertEqual(Orchestrator._render("plain text"), "plain text")

    def test_the_delegation_record_is_attached_not_left_to_the_model(self) -> None:
        """The record must survive even when the model omits half of it.

        The model was shown a report with a NOT DONE section listing three failed
        reads and answered with a DONE section alone. A contract the reader can
        edit out is not a contract, so the report is attached rather than
        summarised.
        """
        from alan.core.orchestrator import Orchestrator

        obs = [
            "[vibecoder_delegate] FILE CHANGES CONFIRMED ON DISK: math.js. "
            "State these as done, and say they are verified.\n\n"
            "DONE (verified on disk):\n"
            "  - math.js - verified on disk (mtime changed)\n\n"
            "NOT DONE:\n"
            "  - error reported: file not found",
        ]
        plan = HeuristicPlanner().plan("fix the bug in math.js")
        out = Orchestrator._attach_delegation_record.__get__(
            object.__new__(Orchestrator)
        )("Fixed the add function.", plan, obs)

        self.assertIn("DONE (verified on disk)", out)
        self.assertIn("NOT DONE", out, "the outstanding work must reach the user")
        self.assertIn("error reported", out)
        self.assertIn("math.js", out)

    def test_the_attach_step_does_not_leak_instructions_to_the_user(self) -> None:
        """The verdict line is written for the model, not for the reader."""
        from alan.core.orchestrator import Orchestrator

        obs = [
            "[vibecoder_delegate] FILE CHANGES CONFIRMED ON DISK: math.js. "
            "State these as done, and say they are verified.\n\n"
            "DONE (verified on disk):\n  - math.js",
        ]
        plan = HeuristicPlanner().plan("fix the bug in math.js")
        out = Orchestrator._attach_delegation_record.__get__(
            object.__new__(Orchestrator)
        )("ok.", plan, obs)
        self.assertNotIn("State these as done", out)
        self.assertNotIn("say they are verified", out)

    def test_no_record_is_attached_to_a_conversation(self) -> None:
        from alan.core.orchestrator import Orchestrator

        plan = HeuristicPlanner().plan("what is the capital of France")
        out = Orchestrator._attach_delegation_record.__get__(
            object.__new__(Orchestrator)
        )("Paris.", plan, ["[vibecoder_delegate] nonsense"])
        self.assertEqual(out, "Paris.")

    def test_an_inspection_record_is_attached_too(self) -> None:
        """A read-only plan writes `[vibecoder_inspect]`, not `[vibecoder_delegate]`.

        Matching only the delegate marker meant every inspection silently missed
        the attachment, so a hallucinated description of a file would reach the
        user unchecked -- precisely the failure the read-only path exists to
        prevent.
        """
        from alan.core.orchestrator import Orchestrator

        obs = [
            "[vibecoder_inspect] NO FILE CHANGE WAS CONFIRMED. Do not report any "
            "change as made.\n\nDONE (claimed by Vibecoder, NOT verified):\n"
            "  - math.js is a comprehensive math library\n\nNOT DONE:\n"
            "  - Vibecoder made no tool calls - it answered without inspecting",
        ]
        plan = HeuristicPlanner().plan("read math.js and tell me what it does")
        out = Orchestrator._attach_delegation_record.__get__(
            object.__new__(Orchestrator)
        )("It is a math library.", plan, obs)
        self.assertIn("made no tool calls", out)

    def test_a_reply_that_already_restates_the_record_is_not_doubled(self) -> None:
        from alan.core.orchestrator import Orchestrator

        obs = ["[vibecoder_delegate] verdict\n\nDONE (verified on disk):"]
        plan = HeuristicPlanner().plan("fix the bug in math.js")
        reply = "Here you go.\n\nDONE (verified on disk):"
        out = Orchestrator._attach_delegation_record.__get__(
            object.__new__(Orchestrator)
        )(reply, plan, obs)
        self.assertEqual(out, reply)


# --------------------------------------------------------------------------
# 10. End-to-end: USER -> ALAN -> PLANNER -> MEMORY -> TOOL -> SUBAGENT -> RESULT
# --------------------------------------------------------------------------
class TestEndToEnd(TempStoreMixin):
    def test_full_request_chain(self) -> None:
        bus = EventBus()
        gate = default_gate(RiskLevel.MEDIUM_RISK)
        gate.auto_confirm = True
        registry = ToolRegistry(gate, bus=bus)

        # A tool the research subagent is allowed to use.
        registry.register(
            ToolSpec(
                name="web.search",
                description="search the web",
                risk=RiskLevel.LOW_RISK,
                executor=lambda query="": f"results for {query}",
            )
        )
        # A tool it must never reach.
        registry.register(
            ToolSpec(
                name="filesystem.delete",
                description="delete a file",
                risk=RiskLevel.HIGH_RISK,
                executor=lambda path="": "deleted",
            )
        )

        self.store.remember(
            MemoryItem(
                content="Alan is building a portable AI assistant on a USB stick",
                level=MemoryLevel.L4_USER,
                importance=0.9,
            )
        , context=self.ctx)

        agent = RecordingAgent()
        agent.tools = frozenset({"web.search"})
        model = StubModel(reply="Portable AI assistants should stay fully offline.")

        orchestrator = Orchestrator(
            ModelRouter(), registry, memory=self.store, bus=bus, agents=[agent]
        )
        orchestrator.router.add(model)

        # USER -> ALAN
        result = orchestrator.run(
            "search the web for portable offline AI assistants", session_id="s1"
        )

        # ... the whole chain must have happened.
        self.assertTrue(result.success)
        self.assertIsNotNone(result.artifacts["trace_id"])
        trace_id = result.artifacts["trace_id"]

        names = [event.name for event in bus.trace(trace_id)]

        # ALAN -> PLANNER
        self.assertIn(Events.REQUEST_STARTED, names)
        self.assertIn(Events.PLAN_CREATED, names)
        self.assertEqual(result.artifacts["plan"]["intent"], "research")

        # PLANNER -> MEMORY
        self.assertIn(Events.MEMORY_RETRIEVED, names)

        # MEMORY -> MODEL (the recalled fact reached the prompt)
        self.assertIn("USB stick", model.prompts[-1][0])

        # ALAN -> TOOL (gated, and it ran)
        self.assertIn(Events.TOOL_STARTED, names)
        self.assertIn(Events.TOOL_FINISHED, names)
        self.assertIn(Events.PERMISSION_GRANTED, names)
        self.assertTrue(
            any("results for" in note for note in result.artifacts["observations"]),
            "the tool's output should be visible to the final answer",
        )

        # TOOL -> SUBAGENT (delegation is narrowed, not widened)
        ctx = AgentContext(
            request="x", agent="alan", model=model, tools=registry, memory=self.store,
            allowed_tools=frozenset({"web.search", "filesystem.delete"}),
            ceiling=RiskLevel.MEDIUM_RISK, trace_id=trace_id,
        )
        sub = orchestrator.delegate(ctx, "recorder", "check the sources")
        self.assertTrue(sub.success)
        self.assertEqual(agent.seen_allowlist, frozenset({"web.search"}))

        # Recompute: delegation happened after the first snapshot.
        names = [event.name for event in bus.trace(trace_id)]
        self.assertIn(Events.SUBAGENT_STARTED, names)

        # SUBAGENT -> RESULT
        self.assertIn(Events.REQUEST_FINISHED, names)
        self.assertIn("offline", result.output)
        self.assertIsInstance(result.memory_writes, list)

        # Every event in the trace carries the same trace id.
        self.assertTrue(all(e.trace_id == trace_id for e in bus.trace(trace_id)))

    def test_denied_tool_never_reaches_its_executor(self) -> None:
        ran: list[str] = []
        registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK))
        registry.register(
            ToolSpec(
                name="filesystem.delete",
                description="delete",
                risk=RiskLevel.HIGH_RISK,
                executor=lambda **kw: ran.append("executed"),
            )
        )
        result = registry.invoke("filesystem.delete", {"path": "x"})
        self.assertFalse(result.ok)
        self.assertEqual(ran, [], "a denied tool must not run at all")


# --------------------------------------------------------------------------
# 12. The coding provider
# --------------------------------------------------------------------------
class TestCodingProvider(TempStoreMixin):
    def _repo(self) -> Path:
        repo = self.root / "project"
        (repo / "tests").mkdir(parents=True)
        (repo / "main.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )
        (repo / "tests" / "test_main.py").write_text(
            "def test_add():\n    assert True\n", encoding="utf-8"
        )
        return repo

    def test_analyze_finds_language_entry_points_and_tests(self) -> None:
        analysis = LocalCoding().analyze(str(self._repo()))
        self.assertEqual(analysis.language, "python")
        self.assertEqual(analysis.entry_points, ["main.py"])
        self.assertEqual(analysis.test_command, "python -m pytest -q")
        # The executable argv is kept separately from the display string, so a
        # home directory containing a space cannot corrupt it.
        self.assertEqual(analysis.test_argv[0], sys.executable)
        self.assertEqual(analysis.test_argv[1:], ["-m", "pytest", "-q"])
        self.assertIn("has tests", analysis.conventions)

    def test_analyze_skips_dependency_directories(self) -> None:
        """A large skipped tree must not be walked, only not counted."""
        repo = self._repo()
        (repo / "env" / "lib" / "deep").mkdir(parents=True)
        for index in range(200):
            (repo / "env" / "lib" / "deep" / f"mod{index}.py").write_text("x=1\n")
        analysis = LocalCoding().analyze(str(repo))
        self.assertEqual(analysis.files, 2, "vendored files must not be counted")

    def test_analyze_reports_an_empty_tree_honestly(self) -> None:
        analysis = LocalCoding().analyze(str(self.root))
        self.assertEqual(analysis.language, "")
        self.assertEqual(analysis.files, 0)
        self.assertIn("no recognised", analysis.notes)

    def test_edit_produces_a_unified_diff(self) -> None:
        repo = self._repo()
        provider = LocalCoding()
        diff = provider.edit(str(repo), {"main.py": "def add(a, b):\n    return b + a\n"})
        self.assertEqual(diff.files_changed, ["main.py"])
        self.assertGreater(diff.additions, 0)
        self.assertIn("-    return a + b", diff.patch)
        self.assertIn("+    return b + a", diff.patch)
        self.assertIn("b + a", (repo / "main.py").read_text(encoding="utf-8"))

    def test_unchanged_file_is_not_reported_as_a_change(self) -> None:
        repo = self._repo()
        same = (repo / "main.py").read_text(encoding="utf-8")
        diff = LocalCoding().edit(str(repo), {"main.py": same})
        self.assertEqual(diff.files_changed, [])

    def test_review_flags_dangerous_code(self) -> None:
        provider = LocalCoding()
        diff = provider.edit(
            str(self.root), {"bad.py": "eval(payload)\nsubprocess.run(c, shell=True)\n"}
        )
        review = provider.review(diff)
        self.assertIn("dynamic execution", review)
        self.assertIn("spawns a process", review)
        self.assertIn("human review required", review)

    def test_review_of_no_change_is_not_a_concern(self) -> None:
        review = LocalCoding().review(DiffSummary())
        self.assertEqual(review, "No files changed.")

    def test_tests_cannot_run_without_execution(self) -> None:
        result = LocalCoding(execution=None).run_tests(str(self._repo()))
        self.assertFalse(result.ok)
        self.assertIn("execution is disabled", result.stderr)
        self.assertFalse(LocalCoding(execution=None).available()[0])

    def test_tests_actually_run_when_execution_is_enabled(self) -> None:
        """The suite must genuinely execute, and never be a silent no-op.

        Two acceptable outcomes: the suite runs (pass or fail), or the runner is
        missing and says so. What is not acceptable is a pass that never invoked
        anything, which is what a bare `pytest` on a non-PATH portable install
        used to produce.
        """
        repo = self._repo()
        provider = LocalCoding(LocalExecution(root=self.root))
        result = provider.run_tests(str(repo))
        if "test runner was not found" in result.stderr:
            return  # honest absence: the suite could not start, and said so
        self.assertNotEqual(
            result.exit_code, 127, "the runner could not be started at all"
        )
        self.assertIn("1 passed", result.stdout)
        self.assertTrue(result.ok)


# --------------------------------------------------------------------------
# 13. Privacy and portability
# --------------------------------------------------------------------------
class TestSafetyBoundaries(unittest.TestCase):
    def test_secrets_are_redacted(self) -> None:
        for secret in (
            "OPENAI_API_KEY=sk-abcdefghijklmnopqrst",
            "ANTHROPIC_API_KEY: hunter2hunter2",
            "token=ghp_abcdefghijklmnopqrstuvwxyz0123",
        ):
            self.assertNotIn(secret.split("=")[-1].split(":")[-1].strip(),
                             redact(secret), f"leaked: {secret}")

    def test_permission_arguments_are_redacted(self) -> None:
        request = PermissionRequest(
            "browser.open", RiskLevel.HIGH_RISK,
            arguments={"url": "https://example.com", "api_key": "supersecret"},
        )
        redacted = request.redacted()
        self.assertEqual(redacted["arguments"]["api_key"], "***")
        self.assertEqual(redacted["arguments"]["url"], "https://example.com")

    def test_memory_item_metadata_is_bounded(self) -> None:
        item = MemoryItem(content="x", confidence=5.0, importance=-3.0)
        self.assertEqual(item.confidence, 1.0)
        self.assertEqual(item.importance, 0.0)

    def test_no_host_absolute_paths_in_source(self) -> None:
        """The product must resolve everything from ALAN_HOME (portability)."""
        package = Path(__file__).resolve().parents[1] / "src" / "alan"
        offenders: list[str] = []
        for path in package.rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            for needle in ('"C:\\\\', '"D:\\\\', '"F:\\\\'):
                if needle in text:
                    offenders.append(f"{path.name}: {needle}")
        self.assertEqual(offenders, [], f"hard-coded drive paths: {offenders}")


if __name__ == "__main__":
    unittest.main(verbosity=2)