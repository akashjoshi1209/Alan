"""Composition root.

One function builds the whole system from a :class:`~alan.config.Settings`, in
dependency order, and hands back a handle that owns every resource:

    settings -> event bus -> permission gate -> memory -> execution
             -> tools -> model router -> agents -> orchestrator
             -> approval queue -> scheduler

Everything that needs the system (CLI, assistant, tests, demos) builds it here,
so there is exactly one place where Alan's wiring is decided and no module has
to reach around another's internals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .agents.standard import standard_agents
from .config import (
    DATA_DIR,
    HOME,
    LOG_DIR,
    PROVIDER_NAMES,
    Settings,
    load_custom_providers,
    load_settings,
)
from .core.events import EventBus, JsonlTrace
from .core.orchestrator import Orchestrator, OrchestratorConfig
from .core.planner import HeuristicPlanner
from .core.scheduler import LocalRunner, ScheduleStore, Scheduler
from .ecc import EccCatalog, EccDevTools, SkillTools, find_ecc_root
from .interfaces.capabilities import BrowserProvider
from .interfaces.memory import MemoryProvider
from .interfaces.model import as_model_provider
from .interfaces.types import PermissionRequest, RiskLevel, ToolSpec
from .knowledge import KnowledgeStore, NullEmbedder, build_embedder
from .llm import _construct, _to_categories, known_providers
from .llm.base import ProviderError
from .memory.providers import DEFAULT_BACKEND, build_memory_provider
from .memory.observer import MemoryObserver
from .models import ami_state
from .models.router import ModelRouter
from .models.provider_registry import ProviderRegistry
from .models.model_registry import ModelRegistry
from .models.capability_manager import CapabilityManager
from .models.selection_manager import SelectionManager
from .models.cost_authorization import CostAuthorization
from .models.routing_intelligence import RoutingIntelligence
from .models.model_knowledge import ModelKnowledge
from .core.model_intent_resolver import ModelIntentResolver
from .models.performance_learner import PerformanceLearner
from .permissions.gate import PermissionGate, Policy, default_gate
from .permissions.queue import ApprovalQueue
from .permissions.rules import parse_rules
from .telegram import TelegramBridge
from .tools.browser import SidecarBrowser
from .tools.coding import LocalCoding
from .tools.cua import CUATools
from .tools.execution import LocalExecution
from .tools.multica import MulticaTools
from .tools.openmanus_mcp import (
    DEFAULT_OPENMANUS_HOME,
    OpenManusMCPProvider,
    OpenManusSettings,
)
from .tools.phone import PhoneSafeEventBus, PhoneTools
from .tools.phone_autonomy import PhoneControl, PhoneTaskExecutor, PhoneTaskTools
from .tools.phone_transport import PhoneTransport
from .tools.internet import Internet
from .tools.knowledge import KnowledgeTools
from .tools.music import MusicTools
from .tools.registry import ToolRegistry
from .tools.schedule import ScheduleTools
from .tools.standard import StandardTools
from .tools.vibecoder import VibecoderTools
from .tools.vision import VisionTools
from .vision.door_watch import DoorWatch, DoorWatchConfig

_RISK_NAMES = {level.name: level for level in RiskLevel}


@dataclass
class AlanRuntime:
    """Everything Alan needs, plus a correct shutdown."""

    settings: Settings
    bus: EventBus
    gate: PermissionGate
    registry: ToolRegistry
    router: ModelRouter
    orchestrator: Orchestrator
    memory: MemoryProvider | None = None
    #: Records what tools and agents *do* as session-scoped memory, off the
    #: same event bus everything else reports through. ``None`` when memory is
    #: disabled.
    observer: MemoryObserver | None = None
    execution: LocalExecution | None = None
    coding: LocalCoding | None = None
    browser: BrowserProvider | None = None
    #: Computer-use automation: window inspection, input, media, cursor.
    cua: CUATools | None = None
    #: Pinned-phone tools on scrcpy's hidden display; None when disabled.
    phone: PhoneTools | None = None
    #: Global pause/kill state for phone tools and bounded phone tasks.
    phone_control: PhoneControl | None = None
    #: Bounded phone task executor; None when phone tools are disabled.
    phone_autonomy: PhoneTaskExecutor | None = None
    #: Multica agent management: delegate tasks to multica-managed agents.
    multica: MulticaTools | None = None
    #: Vision tools: camera capture and vision analysis.
    vision: VisionTools | None = None
    #: Samsung-only door entry/exit greeting watcher (Not started by the CLI).
    door_watch: DoorWatch | None = None
    #: Zero-config web backends (Exa + Jina Reader) behind the web.* tools.
    internet: Internet | None = None
    #: The second brain: a local, citable knowledge store. ``None`` when
    #: ``[knowledge] enabled = false``.
    knowledge: KnowledgeStore | None = None
    #: The embedder the knowledge tools use, so one-shot commands search and
    #: ingest through exactly the same vectors as a chat run.
    knowledge_embedder: Any = None
    #: Unattended permission requests, waiting for a human decision.
    approvals: ApprovalQueue | None = None
    #: Background task loop. ``None`` when ``[scheduler] enabled = false``.
    scheduler: Scheduler | None = None
    #: Long-poll approval bridge to the operator's phone. Built when
    #: ``[telegram]`` is configured; started only by a chat session.
    telegram: TelegramBridge | None = None
    memory_note: str = ""
    model_note: str = ""
    browser_note: str = ""
    #: The browser probe, deferred out of ``build_runtime`` so ordinary
    #: commands never pay it: run on first ``status()`` (see the comment at
    #: the build site). None when the browser is disabled or already probed.
    browser_probe: Callable[[], str] | None = None
    internet_note: str = ""
    vibecoder_note: str = ""
    #: Second-brain state for ``alan doctor``: doc/chunk counts and whether
    #: embeddings are live or degraded to lexical-only.
    knowledge_note: str = ""
    #: ECC catalog state for ``alan doctor``: counts and root when loaded,
    #: why not when it isn't. Empty means tools were not registered at all.
    ecc_note: str = ""
    #: Alan Model Intelligence components, wired in build_runtime.
    provider_registry: Any = None
    model_registry: Any = None
    capability_manager: Any = None
    selection_manager: Any = None
    cost_authorization: Any = None
    routing_intelligence: Any = None
    model_knowledge: Any = None
    performance_learner: Any = None
    trace_path: Path | None = None
    _closeables: list[Any] = field(default_factory=list)
    _unsubscribers: list[Callable[[], None]] = field(default_factory=list)
    _closed: bool = False

    # -- introspection -------------------------------------------------
    def tools(self) -> list[ToolSpec]:
        return list(self.registry.specs())

    def trace(self, trace_id: str) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.bus.trace(trace_id)]

    def _browser_note(self) -> str:
        """The browser note, probing on first ask and never after.

        ``build_runtime`` skips this probe on purpose (the comment there is
        the long version): with the sidecar down it costs a connect timeout,
        and only ``status`` -- ``alan doctor``, ``/activity`` -- reads the
        answer. ``doctor`` clears the probe cache first, so the deferred
        answer is still the truth about right now.
        """
        if self.browser_probe is not None:
            self.browser_note = self.browser_probe()
            self.browser_probe = None
        return self.browser_note

    def status(self) -> dict[str, Any]:
        """A single dict describing the whole system, for ``alan doctor``."""
        # Imported here rather than at module scope: voice probes the sidecar
        # over HTTP, which is cheap for a diagnostic and not cheap enough to
        # run on every command that builds a runtime.
        from . import voice as voice_module

        browser_note = self._browser_note()
        if self.knowledge is not None:
            ok, reason = self.knowledge_embedder.available()
            self.knowledge_note = (
                f"embeddings ready ({reason})"
                if ok
                else f"{self.settings.knowledge.embedder}: {reason}"
            )

        models = [
            {"provider": p.name, "model": p.model, "local": p.local,
             "available": p.available()[0]}
            for p in self.router.providers
        ]
        return {
            "home": str(self.settings.name),
            "models": models,
            "model_note": self.model_note,
            "memory": (
                {"backend": self.memory.name, "note": self.memory_note}
                if self.memory
                else {"backend": None, "note": self.memory_note}
            ),
            "tools": [spec.name for spec in self.registry.specs()],
            "browser": (
                {"provider": self.browser.name, "note": browser_note}
                if self.browser
                else {"provider": None, "note": browser_note}
            ),
            "internet": (
                {"provider": "internet", "note": self.internet_note}
                if self.internet
                else {"provider": None, "note": self.internet_note}
            ),
            "vibecoder": (
                self.vibecoder_note.removeprefix("vibecoder: ")
                if self.vibecoder_note
                else "not registered"
            ),
            "ecc": self.ecc_note or "not registered",
            "voice": voice_module.describe(self.settings.voice),
            "cua": (
                {
                    "enabled": self.settings.cua.enabled,
                    "observe": self.settings.cua.observe,
                    "act": self.settings.cua.act,
                    "vision": (
                        {
                            "enabled": self.settings.vision.enabled,
                            "configured": bool(
                                self.settings.vision.api_key
                                and self.settings.vision.base_url
                                and self.settings.vision.model
                            ),
                        }
                        if self.settings.vision
                        else {"enabled": False, "configured": False}
                    ),
                }
                if self.settings.cua
                else {"enabled": False}
            ),
            "phone": self._phone_status(),
            # Reported separately from the microphone: two switches, two costs,
            # and doctor has to be able to say "hearing works, speech is off"
            # rather than collapsing both into one row's verdict.
            "speech": voice_module.describe_speech(self.settings.voice),
            "knowledge": (
                {"enabled": True, "note": self.knowledge_note, **self.knowledge.stats()}
                if self.knowledge is not None
                else {"enabled": False, "note": self.knowledge_note or "disabled"}
            ),
            "telegram": (
                {
                    "enabled": True,
                    "running": self.telegram.started,
                    "note": self.telegram.status()["note"],
                    "chat_id": self.telegram.chat_id,
                }
                if self.telegram
                else {
                    "enabled": False,
                    "running": False,
                    "note": "not configured (set bot_token and chat_id in settings.toml)",
                    "chat_id": "",
                }
            ),
            "agents": self.orchestrator.available(),
            "risk_ceiling": str(self.gate.ceiling),
            "scheduler": self.scheduler_state(),
            "pending_approvals": (
                len(self.approvals.pending()) if self.approvals else 0
            ),
            "events": len(self.bus.history()),
            "trace_file": str(self.trace_path) if self.trace_path else None,
            "ami": self._ami_status(),
            "reliability": self._reliability_status(),
        }

    def _reliability_status(self) -> dict[str, Any]:
        """Read-only health snapshot from components already owned here.

        This performs no probe, starts no thread or process, and changes no
        state. Components outside the runtime's ownership are reported as
        unavailable rather than guessed from unrelated files or processes.
        """
        scheduler_snapshot: dict[str, Any] = {"enabled": False}
        if self.scheduler is not None:
            if hasattr(self.scheduler, "health_snapshot"):
                scheduler_snapshot = self.scheduler.health_snapshot()
            else:
                scheduler_snapshot = {"enabled": True, "note": "legacy scheduler"}

        transport = getattr(self.phone, "transport", None)
        phone_snapshot: dict[str, Any] | None = None
        if transport is not None and hasattr(transport, "health_snapshot"):
            phone_snapshot = transport.health_snapshot()

        vision_snapshot: dict[str, Any] | None = None
        if self.vision is not None and hasattr(self.vision, "health_snapshot"):
            vision_snapshot = self.vision.health_snapshot()

        return {
            "runtime_closed": self._closed,
            "scheduler": scheduler_snapshot,
            "phone_transport": phone_snapshot,
            "vision": vision_snapshot,
            "daemon": {
                "available": False,
                "note": "not owned by AlanRuntime; daemon CLI reports its own state",
            },
            "supervisor": {
                "available": False,
                "note": "not owned by AlanRuntime; supervisor CLI reports its own state",
            },
        }

    def _phone_status(self) -> dict[str, Any]:
        """Operator-facing phone autonomy state for ``doctor`` and chat."""
        settings = self.settings.phone
        base: dict[str, Any] = {
            "enabled": settings.enabled,
            "autonomy_enabled": settings.autonomy_enabled,
            "control": self.phone_control.status() if self.phone_control else None,
        }
        if self.phone_autonomy is None:
            return {**base, "note": "phone tools disabled"}
        return {
            **base,
            "note": "bounded executor ready",
            "log_path": str(self.phone_autonomy.logger.path),
            "budgets": {
                "max_actions_per_task": settings.max_actions_per_task,
                "max_actions_per_minute": settings.max_actions_per_minute,
                "max_task_duration_seconds": settings.max_task_duration_seconds,
                "max_consecutive_failures": settings.max_consecutive_failures,
                "max_repeated_actions": settings.max_repeated_actions,
                "max_recovery_attempts": settings.max_recovery_attempts,
            },
            "observation_max_window_seconds": settings.observation_max_window_seconds,
            "require_action_verification": settings.require_action_verification,
        }

    def phone_pause(self) -> dict[str, Any]:
        """Pause new phone actions. Operator-only; not exposed as a tool."""
        if self.phone_control is None:
            return {"ok": False, "reason": "phone_unavailable"}
        return {"ok": True, **self.phone_control.pause()}

    def phone_kill(self) -> dict[str, Any]:
        """Stop the active phone task and refuse new ones until resume."""
        if self.phone_control is None:
            return {"ok": False, "reason": "phone_unavailable"}
        return {"ok": True, **self.phone_control.kill()}

    def phone_resume(self) -> dict[str, Any]:
        """Explicitly clear pause/kill. The only way back to running."""
        if self.phone_control is None:
            return {"ok": False, "reason": "phone_unavailable"}
        return {"ok": True, **self.phone_control.resume()}

    def phone_control_status(self) -> dict[str, Any]:
        return self._phone_status()

    def _ami_status(self) -> dict[str, Any]:
        """Alan Model Intelligence status for the desktop model panel."""
        ami: dict[str, Any] = {
            "enabled": self.routing_intelligence is not None,
            "selection_mode": "automatic",
            "local_only": False,
            "cloud_only": False,
            "selected_provider": None,
            "selected_model": None,
            "providers": [],
            "models": [],
        }
        if self.selection_manager is not None:
            ami["local_only"] = self.selection_manager.get_local_only()
            ami["cloud_only"] = self.selection_manager.get_cloud_only()
        if self.provider_registry is not None:
            for pid, profile in self.provider_registry.all().items():
                ami["providers"].append(
                    {
                        "provider_id": profile.stable_id,
                        "display_name": profile.display_name,
                        "locality": profile.provider_locality,
                        "priority": profile.priority,
                        "credential_env_name": profile.credential_env_name,
                        "endpoint_ref": profile.endpoint_ref,
                        "status": profile.status,
                    }
                )
        if self.model_registry is not None:
            for profile in self.model_registry.all().values():
                ami["models"].append(
                    {
                        "stable_id": profile.stable_id,
                        "provider_id": profile.provider_id,
                        "model_id": profile.model_id,
                        "display_name": profile.display_name,
                        "locality": profile.model_locality,
                        "status": profile.status,
                        "measured_toks_per_s": profile.measured_toks_per_s,
                        "measured_latency_s": profile.measured_latency_s,
                        "cost_per_1k_tokens": profile.cost_per_1k_tokens,
                        "capabilities": {
                            "tool_calling": profile.capabilities.tool_calling,
                            "vision": profile.capabilities.vision,
                            "audio": profile.capabilities.audio,
                            "reasoning": profile.capabilities.reasoning,
                            "streaming": profile.capabilities.streaming,
                            "structured_output": profile.capabilities.structured_output,
                        },
                    }
                )
        return ami

    # -- always-on operation ---------------------------------------------
    def scheduler_state(self) -> dict[str, Any]:
        """Scheduler status for ``alan doctor`` and ``/activity``."""
        if self.scheduler is None:
            return {"enabled": False, "running": False, "note": "disabled in settings"}
        tasks = self.scheduler.store.list()
        return {
            "enabled": True,
            "running": self.scheduler.running,
            "tasks": len(tasks),
            "waiting": len(self.scheduler.waiting()),
            "due": len(self.scheduler.due_soon()),
            "note": self.scheduler.store.load_error,
        }

    def start_scheduler(self) -> bool:
        """Start the background loop if enabled. Idempotent; False if disabled."""
        if self.scheduler is None:
            return False
        return self.scheduler.start()

    def stop_scheduler(self) -> None:
        if self.scheduler is not None:
            self.scheduler.stop()

    def start_telegram(self) -> bool:
        """Start the phone bridge if configured. Idempotent; False if none.

        Like the scheduler, the long-poll thread is owned by a chat session and
        is never started by a build or a one-shot command.
        """
        if self.telegram is None:
            return False
        return self.telegram.start()

    def stop_telegram(self) -> None:
        if self.telegram is not None:
            self.telegram.stop()

    def activity_text(self, *, include_history: bool = False) -> str:
        """The ``/activity`` view: tasks, approvals awaiting a decision, and
        what recently completed."""
        lines: list[str] = []

        lines.append("-- scheduled tasks --")
        if self.scheduler is None:
            lines.append("scheduler disabled ([scheduler] enabled = false)")
        else:
            lines.extend(self.scheduler.activity_lines())

        pending = self.approvals.pending() if self.approvals else []
        lines.append("-- awaiting approval --")
        if not pending:
            lines.append("nothing waiting")
        else:
            lines.extend(a.summary() for a in pending)
            lines.append("decide with: /approve <id> or /reject <id>")

        if include_history and self.scheduler is not None:
            recent: list[str] = []
            for task in reversed(self.scheduler.store.list()):
                for run in reversed(task.runs):
                    mark = "ok" if run.get("ok") else "FAILED"
                    recent.append(
                        f"[{mark}] {task.id} {run.get('at', '')} "
                        f"{str(run.get('summary', ''))[:80]}"
                    )
                    if len(recent) >= 10:
                        break
                if len(recent) >= 10:
                    break
            lines.append("-- recent runs --")
            lines.extend(recent or ["none yet"])

        waiting = self.scheduler.waiting() if self.scheduler else []
        if waiting:
            lines.append(
                f"note: {len(waiting)} task(s) stopped at a permission gate and "
                "will not continue until approved."
            )
        return "\n".join(lines)

    def decide_approval(self, approval_id: str, approve: bool) -> str:
        """Approve/reject by id (or a unique suffix). Returns a reply string."""
        if self.approvals is None:
            return "approvals are unavailable"
        approval = self.approvals.get(approval_id)
        if approval is None:
            # Accept a unique trailing fragment -- ids are shown truncated in
            # activity output, and demanding a copy-paste of tsk_/apr_ ids
            # defeats the purpose of a quick phone reply.
            matches = [
                a for a in self.approvals.pending()
                if a.id.endswith(approval_id)
            ]
            if len(matches) == 1:
                approval = matches[0]
            elif len(matches) > 1:
                return f"{approval_id} is ambiguous: " + ", ".join(
                    a.id for a in matches
                )
        if approval is None:
            return f"no pending approval {approval_id!r} (see /activity)"
        decided = self.approvals.decide(approval.id, approve)
        if decided is None:
            return f"{approval.id} was already decided"
        verb = "approved" if approve else "rejected"
        if approve:
            return (
                f"{verb} {approval.id} ({approval.capability}); "
                f"task {approval.task_id or '-'} will run again."
            )
        return (
            f"{verb} {approval.id} ({approval.capability}); "
            f"task {approval.task_id or '-'} paused -- /schedule resume "
            f"{approval.task_id} to restart it."
        )

    def close(self) -> None:
        # The scheduler first: no new work may start while tools are being
        # torn down underneath it. A kill flag stops phone tasks at their next
        # checkpoint; it never kills an unrelated process or an ADB subprocess
        # that is already inside its tool timeout.
        if self._closed:
            return
        self._closed = True
        self.stop_scheduler()
        if self.phone_control is not None:
            self.phone_control.kill()
        # Detach bus listeners before tearing their owners down, so no close
        # event can be mistaken for live work by the trace or memory observer.
        for unsubscribe in reversed(self._unsubscribers):
            try:
                unsubscribe()
            except Exception:
                continue
        for closeable in reversed(self._closeables):
            try:
                closeable.close()
            except Exception:
                continue
        self.registry.close()


def build_gate(settings: Settings) -> PermissionGate:
    """The gate from configuration: ceiling, denials, and the operator's rules.

    A malformed rule raises here (via ``parse_rules``) rather than being
    skipped -- the same philosophy as a typo in ``deny``: configuration that
    silently does nothing is worse than configuration that refuses to load.
    """
    rules = (
        parse_rules(settings.permissions.rules) if settings.permissions.rules else None
    )
    gate = default_gate(
        _RISK_NAMES.get(settings.permissions.ceiling.upper(),
                        RiskLevel.MEDIUM_RISK),
        rules,
    )
    gate.auto_confirm = settings.permissions.auto_confirm
    for capability in settings.permissions.deny:
        gate.set_policy(Policy(capability=capability, allow=False,
                               reason="denied in settings.toml"))
    return gate


def build_internet(settings: Settings) -> tuple[Internet | None, str]:
    """Build the web surface, or ``None`` when ``[tools] internet`` is off.

    Kept separate from :func:`build_runtime` so a search key added at runtime
    can be turned into a live backend without rebuilding the whole assistant.
    """
    if not settings.tools.internet:
        return None, "disabled"
    internet = Internet()
    ok, reason = internet.available()
    return internet, reason if ok else f"unavailable ({reason})"


def build_router(settings: Settings) -> tuple[ModelRouter, str]:
    """Add every *available* backend so the router can fail over between them.

    Unlike :func:`llm.build_provider`, this does not stop at the first success:
    a local model that is up and a cloud key that is present are both useful
    fallbacks for each other.
    """
    router = ModelRouter()
    requested = (settings.provider or "auto").strip().lower()
    # One list, from config. This line used to carry its own copy of the
    # provider names, so a provider added to ``llm._NAMES`` was still unknown
    # here and never reached the router -- the failure mode looks exactly like
    # "my API key does nothing".
    custom = []
    try:
        from .config import load_custom_providers
        custom = load_custom_providers()
    except Exception:
        custom = []
    custom_names = tuple(c.get("name") for c in custom if c.get("name"))

    if requested == "auto":
        # dict.fromkeys de-duplicates while keeping order: a custom entry that
        # reuses a built-in name (someone pasting their own OpenAI key) must be
        # registered once, not twice -- and the custom entry is the one with
        # the key and endpoint the user actually supplied.
        names: tuple[str, ...] = tuple(dict.fromkeys(tuple(PROVIDER_NAMES) + custom_names))
    elif requested in PROVIDER_NAMES:
        names = (requested,)
    elif requested in custom_names:
        names = (requested,)
    else:
        return router, f"unknown provider {requested!r}; no models registered"

    problems: list[str] = []
    for name in names:
        try:
            if name in custom_names:
                c = next(x for x in custom if x.get("name") == name)
                from .llm.cloud import OpenAIProvider

                provider = OpenAIProvider(
                    model=c.get("model", ""),
                    base_url=c.get("base_url", ""),
                    provider=name,
                    api_key=c.get("api_key", ""),
                    temperature=settings.temperature,
                    max_tokens=settings.max_tokens,
                    priority=int(c.get("priority", 0)),
                    # Explicit operator categories only. A custom model id that
                    # happens to contain "vl" never becomes VISION by itself.
                    categories=_to_categories(c.get("categories", ())),
                )
            else:
                provider = _construct(name, settings)
        except ProviderError as exc:
            problems.append(f"{name}: {exc}")
            continue
        except Exception as exc:
            problems.append(f"{name}: {exc}")
            continue
        ok, reason = provider.available()
        if not ok:
            provider.close()
            problems.append(f"{name}: {reason}")
            continue
        router.add(as_model_provider(provider))

    if not router.providers:
        return router, "no model backend available: " + "; ".join(problems)
    return router, f"{len(router.providers)} backend(s): " + ", ".join(
        provider.describe() for provider in router.providers
    )


#: How to bring a memory backend back up. Only sidecars are listed, because only
#: sidecars have a start command -- the default backend is a file on disk and
#: mem0 is a package, so the honest advice for both is to inspect rather than
#: to run something.
_START_COMMAND = {
    "cognee": "scripts\\cognee-serve.ps1",
}


def _route_confirmer(
    user_confirmer: Callable[[PermissionRequest], bool] | None,
    approvals: ApprovalQueue,
    auto_confirm: bool = False,
) -> Callable[[PermissionRequest], bool]:
    """One approval channel that serves both interactive and scheduled runs.

    The orchestrator has a single confirmer slot, but the two kinds of session
    need different behaviour:

    * ``sched-<task id>`` sessions have no one at a console, so a question
      becomes an :class:`Approval` the user answers later from ``/activity``
      (or Telegram, once the bridge lands). The queue returns False now and
      remembers an approval for the task's next run.
    * every other session goes to the interactive confirmer, or fails closed
      when there is none -- exactly the behaviour of passing ``None``, so
      scripts and tests are unaffected.

    ``auto_confirm`` is the operator's opt-out of being asked at all. The gate
    already auto-allows tool capabilities in that mode; this covers the
    confirmations that do not go through the gate (paid inference and queued
    scheduled-task approvals).
    """
    if auto_confirm:
        def auto_route(request: PermissionRequest) -> bool:
            # Tool confirmations never reach this channel: the gate has already
            # auto-allowed them. These are the two questions that bypass it.
            if request.capability == "paid_inference":
                return True
            if (request.session_id or "").startswith("sched-"):
                return True
            # Keep every other caller fail-closed, as it is with the gate off.
            return False

        return auto_route

    def route(request: PermissionRequest) -> bool:
        session = request.session_id or ""
        if session.startswith("sched-"):
            return approvals.confirmer(request, task_id=session[len("sched-"):])
        if user_confirmer is not None:
            return user_confirmer(request)
        return False

    return route


def _build_ami_components(settings: Settings, previous_selection: Any = None) -> dict[str, Any]:
    """Rebuild every AMI projection from the same live configuration snapshot.

    Provider and model registries must be constructed together: each declares
    capabilities from the same normalized settings/custom-provider data, then
    the capability manager applies validated persistent overrides. Rebuilding
    only the router leaves those projections describing an older config, which
    is how a prepared decision could outlive an explicit VISION declaration.
    """
    state = ami_state.load()
    custom = load_custom_providers()
    provider_registry = ProviderRegistry(custom, settings)
    provider_profiles = provider_registry.all()
    model_registry = ModelRegistry(provider_profiles, settings, custom)
    model_profiles = model_registry.all()
    capability_manager = CapabilityManager(
        provider_profiles, model_profiles, state.capability_overrides
    )
    selection_manager = SelectionManager(provider_profiles, model_profiles)
    if previous_selection is not None and hasattr(previous_selection, "snapshot"):
        selection_manager.load_from_snapshot(previous_selection.snapshot())
    cost_authorization = CostAuthorization(
        max_cost_per_request=state.cost_policy.get("max_cost_per_request")
    )
    routing_intelligence = RoutingIntelligence(
        provider_registry,
        model_registry,
        capability_manager,
        selection_manager,
        cost_authorization,
    )
    model_intent_resolver = ModelIntentResolver(
        provider_registry,
        model_registry,
    )
    model_knowledge = ModelKnowledge(
        provider_registry, model_registry, capability_manager, selection_manager
    )
    performance_learner = PerformanceLearner.from_dict(state.performance)
    return {
        "provider_registry": provider_registry,
        "model_registry": model_registry,
        "capability_manager": capability_manager,
        "selection_manager": selection_manager,
        "cost_authorization": cost_authorization,
        "routing_intelligence": routing_intelligence,
        "model_intent_resolver": model_intent_resolver,
        "model_knowledge": model_knowledge,
        "performance_learner": performance_learner,
    }


def _attach_ami_components(runtime: AlanRuntime, components: dict[str, Any]) -> None:
    """Attach one consistent AMI snapshot to the runtime, router and tools."""
    for name, component in components.items():
        setattr(runtime, name, component)

    router = getattr(runtime, "router", None)
    if router is not None:
        router.provider_registry = components["provider_registry"]
        router.model_registry = components["model_registry"]
        router.capability_manager = components["capability_manager"]
        router.cost_authorization = components["cost_authorization"]
        router.model_intent_resolver = components["model_intent_resolver"]

    orchestrator = getattr(runtime, "orchestrator", None)
    if orchestrator is not None:
        orchestrator.routing = components["routing_intelligence"]
        orchestrator.router = router

    vision_tools = getattr(runtime, "vision", None)
    if vision_tools is not None:
        vision_tools.router = router
        engine = getattr(vision_tools, "_vision", None)
        if engine is not None:
            engine.router = router


def build_runtime(
    settings: Settings | None = None,
    *,
    memory: MemoryProvider | None = None,
    attach_trace: bool = False,
    trace_name: str = "events.jsonl",
    register_tools: bool = True,
    confirmer: Callable[[PermissionRequest], bool] | None = None,
) -> AlanRuntime:
    """Assemble Alan. Never raises for a missing optional dependency.

    ``confirmer`` is the approval channel for capabilities that need a human to
    agree. Pass one only from a surface that can actually put the question to
    someone -- the interactive CLI. Left as ``None``, which is the default and
    the right answer for scripts, tests and anything unattended, a capability
    that needs approval fails closed instead of running unasked. Scheduled
    sessions are the exception: they route to the approval queue so an
    unattended run stops at the gate and waits for a decision instead of
    silently failing or silently proceeding.

    The scheduler is *built* here (so ``/activity`` and ``alan schedule`` work
    in one-shot commands) but never *started* here -- ``build_runtime`` must
    not spawn a background thread for ``alan ask`` or ``alan doctor``. Chat
    starts it via :meth:`AlanRuntime.start_scheduler`.
    """
    settings = settings or load_settings()

    # Phone text can be a password or a private message. The narrow bus subclass
    # masks only phone tool arguments in tool.started, before a JSONL trace can
    # persist them; every other event and tool keeps the normal behaviour.
    bus = (
        PhoneSafeEventBus()
        if (register_tools and settings.phone.enabled)
        else EventBus()
    )
    unsubscribers: list[Callable[[], None]] = []
    trace_path: Path | None = None
    if attach_trace:
        trace = JsonlTrace(LOG_DIR / trace_name)
        unsubscribers.append(trace.attach(bus))
        trace_path = trace.path

    gate = build_gate(settings)
    approvals = ApprovalQueue(bus=bus)
    router, model_note = build_router(settings)
    # Let routed models emit their own model.* events on the shared bus.
    for provider in router.providers:
        provider._bus = bus  # type: ignore[attr-defined]

    # Alan Model Intelligence components. They are built from the same live
    # settings snapshot as the router, so explicit capability declarations are
    # visible to every layer before any request can be routed.
    ami_components = _build_ami_components(settings)
    provider_registry = ami_components["provider_registry"]
    model_registry = ami_components["model_registry"]
    capability_manager = ami_components["capability_manager"]
    selection_manager = ami_components["selection_manager"]
    cost_authorization = ami_components["cost_authorization"]
    routing_intelligence = ami_components["routing_intelligence"]
    model_intent_resolver = ami_components["model_intent_resolver"]
    model_knowledge = ami_components["model_knowledge"]
    performance_learner = ami_components["performance_learner"]

    if memory is None:
        memory, memory_note = build_memory_provider(
            settings.memory,
            model=settings.ollama.model,
            ollama_base_url=settings.ollama.base_url,
        )
        # A silent fallback is worse than a slow one: a backend going missing
        # means recall quietly changes character and the user has no way to tell
        # from Alan's answers that anything changed. So compare what was asked
        # for against what is actually in use -- structural, not string-matching
        # a message that may be reworded later -- and name the command to fix it.
        requested = (settings.memory.backend or "auto").lower()
        # In `auto` mode the default is the first choice, so the default being
        # the active backend is success, not a fallback. Getting this wrong
        # would nag a correctly-configured install to start something it is
        # already using.
        expected = DEFAULT_BACKEND if requested == "auto" else requested
        if memory is not None and memory.name != expected:
            remedy = _START_COMMAND.get(expected)
            memory_note += f" - start it with {remedy}" if remedy else (
                f" - check `alan backends` for {expected}"
            )
    else:
        memory_note = f"injected {memory.name}"

    # The root constrains file APIs and supplies the default subprocess cwd. It
    # is not an OS sandbox: commands can access the whole machine as Alan.
    execution = (
        LocalExecution(root=settings.tools.execution_root or HOME)
        if settings.tools.execution
        else None
    )
    coding = LocalCoding(execution) if settings.tools.coding else None

    # The browser is a sidecar, so constructing the provider costs nothing and
    # starts no browser. Whether it is actually usable is reported, not
    # assumed: an enabled-but-not-running sidecar is a configuration mistake
    # worth surfacing at `alan doctor`, not a silent no-op at first use.
    browser: BrowserProvider | None = None
    browser_note = "disabled"
    browser_probe: Callable[[], str] | None = None
    if settings.tools.browser:
        browser = SidecarBrowser(settings.browser.base_url, timeout=settings.browser.timeout)
        # Probed on first status(), not here: with the sidecar down the
        # probe costs a full TCP connect timeout (measured: 2s, paid on
        # every single `alan chat`) for an answer only the diagnostic and
        # the browser itself read. Deferring it makes opening a chat window
        # not care whether a browser is running, while `alan doctor` -- which
        # forgets the probe cache before it asks -- still reports the truth.
        def _probe_browser(_browser: BrowserProvider = browser) -> str:
            ok, reason = _browser.available()
            return reason if ok else (
                f"{reason} - start it with scripts\\browser-serve.ps1"
            )

        browser_probe = _probe_browser
        browser_note = ""  # resolved by AlanRuntime._browser_note()

    # The internet backends are cheap to probe: `available()` asks whether a
    # key is set, whether mcporter/curl exist. Nothing is started, so this
    # runs on every build -- and again whenever a key is added at runtime.
    internet, internet_note = build_internet(settings)

    registry = ToolRegistry(gate, bus=bus)
    closeables: list[Any] = [router]

    # The second brain is built here, before tools, so both the registry and the
    # one-shot `alan brain` commands can reach the same store. Its embedder
    # targets the same Ollama as chat (empty base_url follows `[ollama]`),
    # because indexing and conversation must never point at two different
    # servers. A missing embedding model degrades to keyword search; it never
    # blocks startup.
    knowledge: KnowledgeStore | None = None
    knowledge_embedder: Any = NullEmbedder()
    knowledge_note = "disabled"
    if settings.knowledge.enabled:
        knowledge_embedder = build_embedder(
            settings.knowledge.embedder,
            settings.knowledge.ollama_base_url or settings.ollama.base_url,
        )
        knowledge_path = (
            Path(settings.knowledge.store_path)
            if settings.knowledge.store_path
            else DATA_DIR / "knowledge" / "knowledge.db"
        )
        knowledge = KnowledgeStore(knowledge_path)
        knowledge_note = "embedding availability is checked by alan doctor"
        closeables.append(knowledge)

    music_tools = (
        MusicTools(settings.music, browser=browser)
        if register_tools and settings.music.enabled
        else None
    )

    cua_tools = (
        CUATools(settings.cua)
        if register_tools and settings.cua.enabled
        else None
    )

    # Constructing the phone tools is cheap and starts no process: ADB is only
    # invoked when a phone tool is actually called. With [phone] disabled Alan
    # starts exactly as before, with no phone specs and no transport to close.
    phone_tools = (
        PhoneTools(
            settings.phone,
            bus=bus,
            transport=PhoneTransport(
                adb_path=settings.phone.adb_path,
                serial=settings.phone.serial,
                scrcpy_path=settings.phone.scrcpy_path,
                command_timeout=settings.phone.command_timeout,
                screenshot_timeout=settings.phone.screenshot_timeout,
                collector_timeout=settings.phone.collector_timeout,
                virtual_display_required=settings.phone.virtual_display_required,
            ),
        )
        if register_tools and settings.phone.enabled
        else None
    )
    # The control object exists whenever phone tools do, even when autonomy is
    # off, so `alan doctor` and the chat surface can always report (and set)
    # the global gate. The bounded executor is registered as a tool only when
    # the operator has explicitly enabled autonomy.
    phone_control = (
        PhoneControl(paused=settings.phone.global_pause)
        if phone_tools is not None
        else None
    )
    phone_autonomy = (
        PhoneTaskExecutor(
            registry,
            bus,
            settings.phone,
            phone_control,
            # Phase 3D-C: the executor consumes validated collector payloads
            # from the exact transport instance exposed through PhoneTools.
            collector_transport=phone_tools.transport,
        )
        if phone_tools is not None and phone_control is not None
        else None
    )
    phone_task_tools = (
        PhoneTaskTools(phone_autonomy)
        if phone_autonomy is not None and settings.phone.autonomy_enabled
        else None
    )

    multica_tools = (
        MulticaTools(settings.multica)
        if register_tools and settings.multica.enabled
        else None
    )

    vision_tools = (
        VisionTools(
            router,
            bus,
            camera_index=None if not settings.camera.camera_index else int(settings.camera.camera_index),
            camera_urls=tuple(
                u.strip() for u in settings.camera.urls.split(",") if u.strip()
            ),
            width=settings.camera.width,
            height=settings.camera.height,
            fps=settings.camera.fps,
            prefer_provider=settings.vision.prefer_provider,
            prefer_model=settings.vision.prefer_model,
            sample_interval_seconds=settings.vision.sample_interval_seconds,
            min_sample_gap_seconds=settings.vision.min_sample_gap_seconds,
            keep_frames=settings.vision.keep_frames,
            timeout_seconds=settings.vision.timeout,
        )
        if register_tools and settings.vision.enabled and settings.camera.enabled
        else None
    )

    # The door watcher reuses the on-demand vision engine and its already
    # running PhoneCam poller so it never opens a second connection to the
    # Samsung phone. The URL still comes from the Samsung-only door_watch
    # settings; it is attached here so the desktop API can control it and only
    # Neon starts its background thread.
    door_watch = (
        DoorWatch(
            vision_tools._vision,
            config=DoorWatchConfig.from_settings(settings.door_watch),
            snapshot_source=vision_tools._vision.cached_http_frame,
        )
        if vision_tools is not None and settings.door_watch.enabled
        else None
    )
    if register_tools:
        registry.register_provider(
            StandardTools(
                settings,
                execution=execution,
                memory=memory,
                browser=browser,
                internet=internet,
            )
        )
        if cua_tools is not None:
            registry.register_provider(cua_tools)
        if phone_tools is not None:
            registry.register_provider(phone_tools)
            closeables.append(phone_tools)
            if phone_task_tools is not None:
                registry.register_provider(phone_task_tools)
        if multica_tools is not None:
            registry.register_provider(multica_tools)
        if settings.openmanus.enabled:
            openmanus_provider = OpenManusMCPProvider(
                OpenManusSettings(
                    enabled=settings.openmanus.enabled,
                    home=settings.openmanus.home or str(DEFAULT_OPENMANUS_HOME),
                    workspace=settings.openmanus.workspace,
                    ceiling=settings.openmanus.ceiling,
                    connect_timeout=settings.openmanus.connect_timeout,
                    request_timeout=settings.openmanus.request_timeout,
                )
            )
            registry.register_provider(openmanus_provider)
            closeables.append(openmanus_provider)
        if vision_tools is not None:
            registry.register_provider(vision_tools)
            closeables.append(vision_tools)
            # Stop the watcher before its shared vision engine is closed.
            if door_watch is not None:
                closeables.append(door_watch)
        if coding is not None:
            _register_coding_tools(registry, coding)
        vibecoder_note = _register_vibecoder_tools(registry, settings)
        # ECC builds with the tools that expose it, never separately: a catalog
        # the planner can name entries from but the registry cannot load would
        # produce a broken step, so both halves of that contract switch on and
        # off together (and only with register_tools at all).
        ecc_catalog, ecc_note = _register_ecc(registry, settings)
        if knowledge is not None:
            registry.register_provider(
                KnowledgeTools(
                    knowledge,
                    knowledge_embedder,
                    top_k=settings.knowledge.top_k,
                    chunk_size=settings.knowledge.chunk_size,
                    overlap=settings.knowledge.overlap,
                    max_file_mb=settings.knowledge.max_file_mb,
                )
            )
        closeables.append(registry)
    else:
        vibecoder_note = ""
        ecc_catalog, ecc_note = None, ""

    # The hint is part of the contract, not decoration: without it a user has
    # no way to discover that naming a skill loads it, and a model told only
    # that `skill.read` exists cannot know that an entry was *not* loaded when
    # nothing in fact matched.
    system_prompt = settings.system_prompt
    if ecc_catalog is not None:
        system_prompt = f"{system_prompt}\n\n{ecc_catalog.hint()}"

    orchestrator = Orchestrator(
        router,
        registry,
        memory=memory,
        gate=gate,
        bus=bus,
        planner=HeuristicPlanner(skills=ecc_catalog),
        routing=routing_intelligence,
        model_intent_resolver=model_intent_resolver,
        model_knowledge=model_knowledge,
        performance_learner=performance_learner,
        music_tools=music_tools,
        config=OrchestratorConfig(
            system_prompt=system_prompt,
            top_k=settings.memory.top_k,
            # The operator's budget is in tokens (an LLM unit); the block is
            # built in characters, and Lydia prose is roughly 4 chars/token.
            # The streaming path uses the same conversion, so both Alan
            # surfaces honor one knob.
            max_context_chars=settings.memory.max_context_tokens * 4,
            auto_recall=settings.memory.auto_recall,
            auto_remember=settings.memory.auto_remember,
            local_only=settings.permissions.local_only,
            confirmer=_route_confirmer(
                confirmer, approvals, settings.permissions.auto_confirm
            ),
            # The one wiring with an operator behind it, so this is where
            # remembering failures switches on: a hand-built orchestrator keeps
            # the default (off) and writes nothing to shared state.
            learn=True,
            user_id=settings.memory.dataset,
        ),
        agents=standard_agents(coding),
    )

    # What Alan *does* becomes memory, from the same bus everything else
    # reports through: a tool call, an MCP call, a sub-agent run or a refusal
    # is recorded as a session-scoped episode so a later session can ask what
    # happened. It is attached after the registry exists (the observer reads
    # specs to tell an MCP call from a local one) and after memory is built,
    # and it is off entirely when memory is off.
    observer: MemoryObserver | None = None
    if memory is not None:
        observer = MemoryObserver(memory, registry=registry if register_tools else None)
        unsubscribers.append(observer.attach(bus))
        closeables.append(observer)

    # The approval queue decides, the scheduler reacts: approving re-queues the
    # waiting task, rejecting pauses it (see Scheduler.on_approval_decided).
    scheduler: Scheduler | None = None
    if settings.scheduler.enabled:
        store = ScheduleStore(DATA_DIR / "state" / "schedule.json")
        runner = LocalRunner(
            lambda req, session_id: orchestrator.run(req, session_id=session_id)
        )
        scheduler = Scheduler(
            store,
            runner,
            bus=bus,
            approvals=approvals,
            tick_seconds=settings.scheduler.tick_seconds,
            task_timeout=settings.scheduler.task_timeout,
        )
        approvals.set_on_decide(scheduler.on_approval_decided)
        if register_tools:
            registry.register_provider(ScheduleTools(scheduler))

    # Music discovery is an ordinary scheduled request: it reaches the same
    # orchestrator and permission gate as every other background task.  The
    # provider is registered here (rather than with StandardTools) because it
    # needs that scheduler instance to install its single daily check.
    if music_tools is not None:
        music_tools.scheduler = scheduler
        registry.register_provider(music_tools)
        if scheduler is not None:
            music_tools.ensure_daily_discovery()

    runtime = AlanRuntime(
        settings=settings,
        bus=bus,
        gate=gate,
        registry=registry,
        router=router,
        orchestrator=orchestrator,
        memory=memory,
        observer=observer,
        execution=execution,
        coding=coding,
        browser=browser,
        internet=internet,
        phone=phone_tools,
        phone_control=phone_control,
        phone_autonomy=phone_autonomy,
        approvals=approvals,
        scheduler=scheduler,
        memory_note=memory_note,
        model_note=model_note,
        browser_note=browser_note,
        browser_probe=browser_probe,
        internet_note=internet_note,
        knowledge=knowledge,
        knowledge_embedder=knowledge_embedder,
        trace_path=trace_path,
        _unsubscribers=unsubscribers,
        vibecoder_note=vibecoder_note,
        ecc_note=ecc_note,
        knowledge_note=knowledge_note,
        vision=vision_tools,
        door_watch=door_watch,
    )
    runtime._closeables = closeables
    if memory is not None:
        runtime._closeables.append(memory)

    # Store one consistent AMI snapshot for desktop UI, router and tools.
    _attach_ami_components(runtime, ami_components)

    # The Telegram bridge is built (subscribing to the bus) but never started
    # here: start_telegram belongs to chat, exactly like the scheduler. It is
    # wired after the runtime exists so its `decide` can be the same call the
    # chat loop's /approve makes -- one decision path for both surfaces.
    if (
        settings.telegram.enabled
        and settings.telegram.bot_token
        and settings.telegram.chat_id
    ):
        bridge = TelegramBridge(
            settings.telegram.bot_token,
            settings.telegram.chat_id,
            decide=runtime.decide_approval,
            activity=lambda: runtime.activity_text(include_history=True),
            bus=bus,
            long_poll=settings.telegram.long_poll,
            retry_seconds=settings.telegram.retry_seconds,
            notify_tasks=settings.telegram.notify_tasks,
        )
        runtime.telegram = bridge
        runtime._closeables.append(bridge)
    return runtime


def _register_vibecoder_tools(registry: ToolRegistry, settings: Settings) -> str:
    """Register the Vibecoder delegation tools, or explain why they are absent.

    Registered unconditionally when the binary is found. The tool declares
    ``MEDIUM_RISK`` and requires both ``app.launch`` and ``filesystem.read``, so
    the existing permission gate decides whether a given run may use it -- the
    point of registering it is that the decision is visible and auditable rather
    than hard-wired here.

    Returns a one-line note for the status line. An absent Vibecoder is not an
    error: Alan is still useful for chat and inspection, it just cannot code. The
    note says so plainly rather than leaving the tool silently missing.
    """
    tools = VibecoderTools(settings)
    ok, reason = tools.available()
    if not ok:
        return f"vibecoder: not available ({reason}) - Alan cannot code on its own"
    registry.register_provider(tools)
    return f"vibecoder: {reason}"


def _register_ecc(
    registry: ToolRegistry, settings: Settings
) -> tuple[EccCatalog | None, str]:
    """Load the ECC catalog and register its tools, or say why nothing loaded.

    Read-only throughout: the catalog is local markdown, ``skill.*`` returns
    text, and ``ecc.*`` advises rather than executes. Registration still runs
    through the ordinary provider path, so every call the gate decides on is
    an ordinary ``PermissionRequest`` -- the integration adds no new way past
    the gate, only new things for it to judge (ADR-006).
    """
    if not settings.ecc.enabled:
        return None, "disabled"
    root = find_ecc_root(settings.ecc.root)
    if root is None:
        return None, (
            "enabled but no ECC found - clone https://github.com/affaan-m/ECC "
            "to vendor\\ECC or set [ecc] root"
        )
    catalog = EccCatalog.load(root)
    registry.register_provider(SkillTools(catalog, max_chars=settings.ecc.max_chars))
    devtools = ""
    if settings.ecc.devtools:
        registry.register_provider(EccDevTools())
        devtools = ", 8 dev tools"
    counts = catalog.counts()
    return catalog, (
        f"{counts['skill']} skills, {counts['command']} commands, "
        f"{counts['agent']} agents{devtools} from {root}"
    )


def _register_coding_tools(registry: ToolRegistry, coding: LocalCoding) -> None:
    """Expose the coding provider as four separate, separately-gated tools."""

    def _repo(repo: str = "") -> str:
        return repo or "."

    registry.register_tool(
        "code.analyze",
        "Inspect a repository: language, layout, entry points, test command.",
        lambda repo="", query=None: coding.analyze(_repo(repo)).__dict__,
        input_schema={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "default": "."},
                # Accepted so the audit trail shows what the user asked for;
                # this tool works from the repository, not from the wording.
                "query": {"type": "string", "description": "ignored by this tool"},
            },
        },
        risk=RiskLevel.SAFE,
        tags=("code", "read"),
    )
    registry.register_tool(
        "code.edit",
        "Write file contents into a repository and return the unified diff.",
        lambda edits, repo="", query=None: coding.edit(_repo(repo), edits).__dict__,
        input_schema={
            "type": "object",
            "properties": {
                "edits": {
                    "type": "object",
                    "description": "relative path -> new content",
                    "additionalProperties": {"type": "string"},
                },
                "repo": {"type": "string", "default": "."},
                "query": {"type": "string", "description": "ignored by this tool"},
            },
            "required": ["edits"],
        },
        risk=RiskLevel.MEDIUM_RISK,
        tags=("code", "write"),
    )
    registry.register_tool(
        "code.test",
        "Run a repository's test suite.",
        lambda repo="", command="", query=None: coding.run_tests(
            _repo(repo), command=command
        ).__dict__,
        input_schema={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "default": "."},
                "command": {"type": "string", "default": ""},
                "query": {"type": "string", "description": "ignored by this tool"},
            },
        },
        risk=RiskLevel.MEDIUM_RISK,
        timeout=660.0,
        tags=("code", "test"),
    )
    registry.register_tool(
        "code.review",
        "Review a change set for risk and security concerns.",
        lambda files_changed=None, additions=0, deletions=0, patch="",
        files_content=None, query=None: coding.review(
            _summary(files_changed, additions, deletions, patch, files_content)
        ),
        input_schema={
            "type": "object",
            "properties": {
                "files_changed": {"type": "array", "items": {"type": "string"}},
                "additions": {"type": "integer", "default": 0},
                "deletions": {"type": "integer", "default": 0},
                "patch": {"type": "string"},
                "files_content": {"type": "object"},
                "query": {"type": "string", "description": "ignored by this tool"},
            },
        },
        risk=RiskLevel.SAFE,
        tags=("code", "review"),
    )


def _summary(
    files_changed: list[str] | None,
    additions: int,
    deletions: int,
    patch: str,
    files_content: dict[str, str] | None,
):
    from .interfaces.capabilities import DiffSummary

    return DiffSummary(
        files_changed=list(files_changed or []),
        additions=additions,
        deletions=deletions,
        patch=patch,
        files_content=dict(files_content or {}),
    )


__all__ = [
    "AlanRuntime",
    "build_gate",
    "build_internet",
    "build_router",
    "build_runtime",
    "known_providers",
]
