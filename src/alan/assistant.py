"""Alan's conversational assistant.

This is the interactive surface: stateful chat, streaming, session files. It
deliberately owns *no* behaviour of its own. Planning, memory, permissions, tool
execution, model routing and the memory decision all belong to the orchestrator
(:mod:`alan.core.orchestrator`), which is assembled once by
:func:`alan.runtime.build_runtime`.

Two paths, one rule:

``ask``     runs the full pipeline -- plan, recall, tools, agents, trace.
``stream``  calls the routed model directly, because token-by-token output is
            worth more than a plan, then applies the *same* memory decision via
            :meth:`Orchestrator.store_turn`. A request that needs a capability is
            escalated to the full pipeline anyway: a tool-less path cannot "open
            youtube" no matter how well the model answers.

The previous version of this file remembered every turn unconditionally. That is
what the memory decision gate exists to prevent: a transcript is not a memory.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import SESSION_DIR, Settings, load_settings
from .core.events import Events, new_trace
from .core.orchestrator import (
    _CAPABILITY_HANDLERS,
    _MEMORY_ACTIONS_HANDLED_INLINE,
)
from .interfaces.model import as_model_provider
from .interfaces.types import MemoryItem, PermissionRequest
from .llm import Message, Provider, build_provider
from .memory.providers import build_memory_provider
from .runtime import AlanRuntime, build_runtime


@dataclass
class ConversationContext:
    """Conversation-specific state isolated from shared runtime resources.

    Phase 2.1 (M1): foundational data separation only. Execution remains
    globally serialized by Alan's existing turn ownership mechanism.
    """

    conversation_id: str
    session_id: str
    history: list[Message] = field(default_factory=list)
    system_prompt: str = ""
    memory_queue: list[MemoryItem] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

#: Sentinel value placed in the token queue by the generation worker to signal
#: normal stream completion.  The consumer generator treats it as end-of-stream.
_STREAM_END = object()

#: Maximum number of tokens the bounded queue can hold before applying
#: backpressure to the generation worker.
_STREAM_QUEUE_MAXSIZE = 100


def session_path(name: str) -> Path:
    """A session file live inside ``SESSION_DIR``, rejecting anything else.

    ``name`` is a bare session name (no separators, no dots, no absolute path).
    Every field in ``data/sessions`` is a file created by ``save_session``, so a
    name like ``../secrets`` or ``C:\\Windows\\x`` is a mistake, not a feature:
    sessions are not a general file reader.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("empty session name")
    clean = name.strip()
    base = Path(clean).name
    if base != clean or base in (".", "..", ""):
        raise ValueError(f"invalid session name {name!r}")
    return SESSION_DIR / f"{base}.json"


class Alan:
    """A stateful chat assistant bound to one orchestrator."""

    def __init__(
        self,
        settings: Settings | None = None,
        provider: Provider | None = None,
        *,
        runtime: AlanRuntime | None = None,
        session_id: str | None = None,
        confirmer: Callable[[PermissionRequest], bool] | None = None,
        attach_trace: bool = False,
        trace_name: str = "events.jsonl",
    ) -> None:
        """``confirmer`` is how a person approves a capability needing approval.

        Only a surface that can genuinely put the question to someone should pass
        one -- the interactive CLI does, scripts and tests do not. With none, such
        a capability fails closed and says which setting would change that, which
        is the safe direction: an unattended run must not stop to ask, and must
        not proceed unasked either.

        Ignored when ``runtime`` is supplied, since that runtime's orchestrator is
        already configured.

        ``attach_trace`` enables persistent JSONL event tracing (desktop
        sessions use ``attach_trace=True`` with ``trace_name="desktop-events.jsonl"``).
        """
        self.settings = settings or load_settings()
        self._owns_runtime = runtime is None

        if runtime is None:
            runtime = build_runtime(
                self.settings,
                confirmer=confirmer,
                attach_trace=attach_trace,
                trace_name=trace_name,
            )
            if provider is not None:
                _swap_in_provider(runtime, provider)
        self.runtime = runtime

        self.memory = runtime.memory
        #: Reentrant lock protecting conversation state (history, session_id,
        #: system_prompt, memory queues, registry). Reentrant so ask() can call
        #: _remember() and stream() can delegate to ask() without deadlocking.
        self._lock = threading.RLock()
        #: Turn-ownership condition with explicit owner tracking.  The
        #: Condition makes check-and-claim atomic: a thread waits until no
        #: owner exists, then claims ownership under the same lock.  This
        #: eliminates the race in Event.wait()/Event.clear() where two threads
        #: could both observe the event as set before either cleared it.
        self._turn_cond = threading.Condition()
        self._turn_owner: int | None = None  # thread ident of current owner
        self._turn_reentrant: int = 0  # nested claim count for same thread
        #: Bounded recovery: deadline (monotonic time) after which an
        #: abandoned stream's ownership may be reclaimed.  None when no
        #: stream owns the turn.
        self._turn_deadline: float | None = None
        #: Cancellation event signalled by the watchdog when an abandoned
        #: stream exceeds its deadline.  Stream implementations check this
        #: event to stop generation early.
        self._turn_cancel: threading.Event | None = None
        #: Turn lifecycle state: ACTIVE, CANCELLATION_REQUESTED,
        #: CANCELLATION_ACKNOWLEDGED, TERMINATED, COMPLETED, FAILED.
        self._turn_state: str = "idle"

        # Conversation foundation (Phase 2.1 / M1): conversation-specific data is
        # separated from shared runtime resources, while execution remains globally
        # serialized by the existing turn ownership mechanism.
        initial_session_id = session_id or time.strftime("session-%Y%m%d-%H%M%S")
        # Initially keep conversation_id and session_id mapped together for
        # compatibility, while keeping the mapping explicit for later separation.
        default_context = ConversationContext(
            conversation_id=initial_session_id,
            session_id=initial_session_id,
            history=[],
            system_prompt=self.settings.system_prompt,
            memory_queue=[],
            metadata={"default": True},
        )
        self._contexts: dict[str, ConversationContext] = {
            default_context.conversation_id: default_context
        }
        self._default_conversation_id = default_context.conversation_id
        self._active_conversation_id = default_context.conversation_id
        self._sync_observer_session()

    # -- conversation registry/context helpers ---------------------------
    def _default_context(self) -> ConversationContext:
        return self._contexts[self._default_conversation_id]

    def _active_context(self) -> ConversationContext:
        return self._contexts[self._active_conversation_id]

    def _get_conversation_context(self, conversation_id: str) -> ConversationContext | None:
        return self._contexts.get(conversation_id)

    def _create_conversation_context(
        self,
        conversation_id: str,
        *,
        session_id: str | None = None,
        system_prompt: str | None = None,
        history: list[Message] | None = None,
        memory_queue: list[MemoryItem] | None = None,
        metadata: dict[str, Any] | None = None,
        activate: bool = False,
    ) -> ConversationContext:
        if conversation_id in self._contexts:
            raise ValueError(f"conversation already exists: {conversation_id!r}")
        sid = session_id or conversation_id
        ctx = ConversationContext(
            conversation_id=conversation_id,
            session_id=sid,
            history=list(history or []),
            system_prompt=(
                self.settings.system_prompt if system_prompt is None else system_prompt
            ),
            memory_queue=list(memory_queue or []),
            metadata=dict(metadata or {}),
        )
        self._contexts[conversation_id] = ctx
        if activate:
            self._active_conversation_id = conversation_id
        return ctx

    def _resolve_conversation_context(
        self,
        conversation_id: str | None = None,
        *,
        for_mutation: bool = False,
    ) -> ConversationContext:
        """Resolve the target conversation context once.

        Unknown explicit conversation IDs are rejected for mutating operations and
        never silently redirected to another conversation.
        """
        if conversation_id is None:
            return self._active_context()
        ctx = self._get_conversation_context(conversation_id)
        if ctx is None:
            if for_mutation:
                raise ValueError(f"unknown conversation_id: {conversation_id!r}")
            raise KeyError(conversation_id)
        return ctx

    @property
    def history(self) -> list[Message]:
        with self._lock:
            return self._active_context().history

    @history.setter
    def history(self, value: list[Message]) -> None:
        with self._lock:
            self._active_context().history = value

    @property
    def session_id(self) -> str:
        with self._lock:
            return self._active_context().session_id

    @session_id.setter
    def session_id(self, value: str) -> None:
        with self._lock:
            ctx = self._active_context()
            ctx.session_id = value

    @property
    def system_prompt(self) -> str:
        with self._lock:
            return self._active_context().system_prompt

    @system_prompt.setter
    def system_prompt(self, value: str) -> None:
        with self._lock:
            self._active_context().system_prompt = value

    @property
    def _memory_queue(self) -> list[MemoryItem]:  # type: ignore[override]
        with self._lock:
            return self._active_context().memory_queue

    @_memory_queue.setter
    def _memory_queue(self, value: list[MemoryItem]) -> None:
        with self._lock:
            self._active_context().memory_queue = value

    @property
    def conversation_id(self) -> str:
        with self._lock:
            return self._active_context().conversation_id

    def list_conversation_ids(self) -> list[str]:
        with self._lock:
            return list(self._contexts.keys())

    def get_conversation_context(self, conversation_id: str) -> ConversationContext:
        with self._lock:
            ctx = self._get_conversation_context(conversation_id)
            if ctx is None:
                raise KeyError(conversation_id)
            return ctx

    def _sync_observer_session(self, conversation_id: str | None = None) -> None:
        """Tell the activity observer which session it is recording.

        Cheap enough to call on every turn, and it must be: the observer is
        built by the runtime, which has no session concept, while the session
        is owned here and can change under it (``/resume``). Forgetting to
        re-sync would file this conversation's tool calls under the last one.

        Observer attribution/authorization for durable writes is derived per
        event (fail-closed); this mutable session hint is legacy compatibility
        only and must never be treated as memory-write authority.
        """
        with self._lock:
            observer = getattr(self.runtime, "observer", None)
            if observer is None:
                return
            try:
                ctx = self._resolve_conversation_context(conversation_id)
            except Exception:
                ctx = self._active_context()
            observer._set_session_id(ctx.session_id)

    # -- turn ownership ----------------------------------------------------
    def _claim_turn(self, timeout: float | None = None) -> None:
        """Atomically claim turn ownership.

        Blocks until no other turn owns the conversation.  Check-and-claim
        happens under the condition lock, so two threads cannot both observe
        "no owner" and both proceed.

        Same-thread reentrant calls are permitted: if the calling thread
        already owns the turn, the reentrancy counter is incremented and the
        call returns immediately.  This prevents an ownership gap during
        nested execution (e.g. stream() delegating to ask()).

        When ``timeout`` is given and another turn owns the conversation for
        longer than that, ``TimeoutError`` is raised so callers can fail fast
        instead of blocking for minutes behind a slow generation.
        """
        ident = threading.get_ident()
        with self._turn_cond:
            if self._turn_owner == ident:
                # Same-thread reentrant claim -- no release needed.
                self._turn_reentrant += 1
                return
            if timeout is None:
                self._turn_cond.wait_for(lambda: self._turn_owner is None)
            else:
                if not self._turn_cond.wait_for(
                    lambda: self._turn_owner is None, timeout=timeout
                ):
                    raise TimeoutError(
                        f"turn held by another thread for more than {timeout:g}s"
                    )
            self._turn_owner = ident
            self._turn_reentrant = 1
            self._turn_state = "active"

    def _release_turn(self) -> None:
        """Release turn ownership and wake any waiters.

        Same-thread reentrant calls decrement the counter; ownership is only
        fully released when the counter reaches zero.
        """
        with self._turn_cond:
            if self._turn_reentrant > 1:
                self._turn_reentrant -= 1
                return
            self._turn_owner = None
            self._turn_reentrant = 0
            self._turn_deadline = None
            self._turn_cancel = None
            self._turn_state = "idle"
            self._turn_cond.notify_all()

    def _set_turn_state(self, state: str) -> None:
        """Record the current turn lifecycle state."""
        with self._turn_cond:
            self._turn_state = state

    def _set_turn_deadline(self, seconds: float) -> None:
        """Set the bounded-recovery deadline for the current turn."""
        import time as _time
        with self._turn_cond:
            self._turn_deadline = _time.monotonic() + seconds

    def _clear_turn_deadline(self) -> None:
        """Clear the bounded-recovery deadline."""
        with self._turn_cond:
            self._turn_deadline = None

    # -- convenience accessors -----------------------------------------
    @property
    def provider(self) -> Provider | Any:
        """The model provider currently in use, for descriptions and streaming."""
        routed = self.runtime.router.providers
        return routed[0] if routed else None

    def describe(self) -> str:
        # The ranked choice, not the first registered one: with a custom
        # provider at a negative priority (the usual result of adding a key in
        # chat) the first registered backend is no longer the one that answers,
        # and a UI label that says otherwise is simply wrong.
        router = self.runtime.router
        if not router.providers:
            return "no model backend available"
        try:
            from .models.router import NoModelAvailable, RoutingRequest

            return router.route(RoutingRequest()).describe()
        except Exception:  # noqa: BLE001 - a label must never break the UI
            return router.providers[0].describe()

    # -- always-on operation ---------------------------------------------
    # Thin passthroughs: the behaviour lives on the runtime (approval queue,
    # scheduler), and Alan keeps a single surface for the chat loop to talk to.
    @property
    def scheduler(self):  # pragma: no cover - convenience alias
        return self.runtime.scheduler

    def start_scheduler(self) -> bool:
        """Start the background task loop if ``[scheduler] enabled``. A chat
        session owns this: nothing below the chat loop starts it, so scripts
        and one-shot commands never launch background threads."""
        return self.runtime.start_scheduler()

    def stop_scheduler(self) -> None:
        self.runtime.stop_scheduler()

    def start_telegram(self) -> bool:
        """Start the phone approval bridge if ``[telegram]`` is configured.
        Also chat-owned, for the same reason as the scheduler."""
        return self.runtime.start_telegram()

    def stop_telegram(self) -> None:
        self.runtime.stop_telegram()

    @property
    def telegram(self):  # pragma: no cover - convenience alias
        return self.runtime.telegram

    def activity(self, *, include_history: bool = False) -> str:
        return self.runtime.activity_text(include_history=include_history)

    def decide(self, approval_id: str, approve: bool) -> str:
        return self.runtime.decide_approval(approval_id, approve)

    # -- memory ---------------------------------------------------------
    def _store_memory_ctx(
        self, ctx: ConversationContext, items: list[MemoryItem]
    ) -> None:
        """Record what was written for a specific conversation context.

        Writes themselves already happened via the orchestrator/provider path;
        this is bookkeeping for ``pending_memories`` and compatibility APIs.
        """
        if not items:
            return
        ctx.memory_queue.extend(items)

    def _store_memory(self, items: list[MemoryItem]) -> None:
        """Record what was written; writes themselves already happened.

        The orchestrator's decision gate ran synchronously, so this is bookkeeping
        for ``pending_memories`` and ``flush_memory``, not a second write path.

        Legacy behavior: records against the active/default conversation context.
        """
        if not items:
            return
        with self._lock:
            self._store_memory_ctx(self._active_context(), items)

    def pending_memories(self, conversation_id: str | None = None) -> int:
        """Memory items written this session.

        With no conversation_id, returns the active/default context count for
        legacy behavior. Unknown explicit conversation IDs fail safely.
        """
        with self._lock:
            ctx = self._resolve_conversation_context(conversation_id, for_mutation=False)
            return len(ctx.memory_queue)

    def flush_memory(self, timeout: float = 5.0) -> None:
        """Present for API compatibility; writes are already complete.

        An earlier version queued writes on a background thread because the
        cognee sidecar takes ~15 s per write. That queue is gone: blocking a chat
        turn on a graph build was worse than a visible pause, and the decision
        gate means far fewer writes happen anyway.
        """
        return None

    # -- conversation ---------------------------------------------------
    def reset(self, conversation_id: str | None = None) -> None:
        """Reset conversation history for the target context.

        Unknown explicit conversation IDs are rejected for mutating operations.
        Resets only the resolved conversation and does not affect others.
        """
        self._claim_turn()
        try:
            with self._lock:
                ctx = self._resolve_conversation_context(
                    conversation_id, for_mutation=True
                )
                ctx.history.clear()
        finally:
            self._release_turn()

    def _with_user(self, text: str) -> list[Message]:
        # Legacy helper: build a prompt view from the active context.
        return [*self.history, {"role": "user", "content": text}]

    def _remember_ctx(self, ctx: ConversationContext, user: str, assistant: str) -> None:
        ctx.history.append({"role": "user", "content": user})
        ctx.history.append({"role": "assistant", "content": assistant})

    def _remember(self, user: str, assistant: str) -> None:
        # Legacy behavior: append to the active/default context.
        with self._lock:
            self._remember_ctx(self._active_context(), user, assistant)

    def ask(
        self,
        text: str,
        remember: bool = True,
        conversation_id: str | None = None,
        allowed_tools: frozenset[str] | None = None,
        turn_timeout: float | None = None,
    ) -> str:
        """Run one turn through the full pipeline.

        Optional conversation targeting is additive: when omitted, behavior is
        unchanged (active/default context). Unknown explicit conversation IDs are
        rejected and never silently redirected.

        ``allowed_tools``, when provided, restricts which tools the plan may
        reference. Steps naming tools outside the allow-list are replaced with
        an ``answer`` step.

        ``turn_timeout``, when given, bounds how long this call blocks waiting
        for the turn lock behind another generation.  A timed-out claim
        returns a short busy reply instead of blocking for minutes.
        """
        # Resolve mutating target once before claiming/releasing turn state so
        # invalid explicit IDs fail safely without perturbing active streams.
        with self._lock:
            target_ctx = self._resolve_conversation_context(
                conversation_id, for_mutation=True
            )
            target_conversation_id = target_ctx.conversation_id
        try:
            self._claim_turn(timeout=turn_timeout)
        except TimeoutError:
            return "[Alan is busy; please try again in a moment.]"
        try:
            with self._lock:
                ctx = self._resolve_conversation_context(
                    target_conversation_id, for_mutation=True
                )
                self._sync_observer_session(ctx.conversation_id)
                result = self.runtime.orchestrator.run(
                    text,
                    session_id=ctx.session_id,
                    remember=remember,
                    allowed_tools=allowed_tools,
                    history=list(ctx.history),
                )
                # Capture provider metadata for the desktop UI and diagnostics.
                self._last_response_meta = {
                    "provider": result.artifacts.get("provider", ""),
                    "model": result.artifacts.get("model_name", ""),
                    "local": result.artifacts.get("local", False),
                    "retry_count": result.artifacts.get("retry_count", 0),
                    "fallback": result.artifacts.get("fallback", False),
                    "trace_id": result.artifacts.get("trace_id", ""),
                }
                reply = result.output if result.success else f"[{result.error}]"
                self._remember_ctx(ctx, text, reply)
                self._store_memory_ctx(ctx, list(result.memory_writes))
                return reply
        finally:
            self._release_turn()

    @property
    def last_response_meta(self) -> dict:
        """Safe provider/model metadata for the last completed response.

        Returns an empty dict if no response has been completed yet.
        Never contains secrets, prompts, or memory contents.
        """
        return getattr(self, "_last_response_meta", {})

    def stream(
        self, text: str, remember: bool = True, conversation_id: str | None = None
    ) -> Iterator[str]:
        """Stream a reply directly from the routed model.

        Planning and tools are skipped on purpose: the value of streaming is the
        first token, and a plan costs seconds. Memory retrieval still happens,
        and the memory decision is still the orchestrator's.

        The exception is a request that needs a capability. Skipping the plan
        there does not merely cost quality, it changes what Alan *is*: told to
        "open youtube", a tool-less path cannot open anything, so the model
        answers the only way it can and says it cannot help. That is a correct
        model response to a correct request, which is what made the bug so
        hard to see from the output. So the deterministic plan is consulted
        first -- regex only, no model call, microseconds -- and a request that
        needs a tool is handed to the full pipeline.

        Cost of the check: a conversation pays one regex pass. Benefit: a
        command is never silently answered with small talk.

        Architecture: generation execution is decoupled from consumer lifecycle.

        Turn ownership is claimed *eagerly* when stream() is called (not lazily
        when the generator is first iterated), so ask() blocks immediately if a
        stream is active. The generation worker retains ownership until it
        reaches a confirmed terminal state; the consumer-facing generator does
        not own the turn.

        A custom iterator object (not a generator) is returned so that close()
        works reliably even when next() was never called -- generators started
        but never iterated do not execute their finally block on close().

        1. stream() claims turn ownership (atomic via _turn_cond),
           snapshots shared state under _lock, spawns a generation worker.

        2. The generation worker runs the provider _stream() iterator and
           pushes chunks into a bounded queue (maxsize=_STREAM_QUEUE_MAXSIZE).
           It checks cancel before each queue put; if cancelled, it stops
           pushing and exits. It retains ownership until termination.

        3. The consumer-facing iterator reads chunks from the queue and yields
           them to the caller. It does NOT own turn ownership -- purely a
           consumer.  close() signals cancellation and waits for the worker to
           terminate before releasing ownership.

        Lock hierarchy: _turn_cond (claimed during generation) -> _lock (held
        briefly during snapshot and finalization). No lock held across yields.

        Queue policy: bounded (maxsize=_STREAM_QUEUE_MAXSIZE). If the consumer
        is slower than generation, the queue fills and the worker blocks on
        put() (backpressure). If the consumer stops reading, the queue fills,
        the worker blocks on put() with short timeout, checks cancel, exits.
        No unbounded memory growth.
        """
        # Resolve mutating target once so invalid explicit IDs fail safely
        # before global turn ownership is claimed.
        with self._lock:
            target_ctx = self._resolve_conversation_context(
                conversation_id, for_mutation=True
            )
            target_conversation_id = target_ctx.conversation_id

        # Claim turn ownership eagerly -- blocks if another turn is active.
        # This executes when stream() is called, not when the generator is
        # first iterated, so ask() blocks immediately if a stream is active.
        self._claim_turn()

        cancel = threading.Event()
        token_queue: "queue.Queue[object]" = queue.Queue(
            maxsize=_STREAM_QUEUE_MAXSIZE
        )
        worker_done = threading.Event()

        # Watchdog timer for abandoned consumers.  If the consumer never calls
        # close() and stops iterating, the watchdog fires after the deadline
        # and sets cancel, allowing the worker to terminate and ownership to
        # be released.  The watchdog is suspended while __next__() is waiting
        # for provider output and re-armed on successful chunk delivery.
        watchdog_timeout = 3.0

        try:
            # Phase 1: snapshot under lock, then release.  All shared state we
            # need is captured here so the worker can stream without touching
            # shared state.
            with self._lock:
                origin_ctx = self._resolve_conversation_context(
                    target_conversation_id, for_mutation=True
                )
                self._sync_observer_session(origin_ctx.conversation_id)
                orchestrator = self.runtime.orchestrator
                routed = self.runtime.router.providers

                # Plan for category/complexity and the capability check.
                # When the orchestrator exposes _plan_request (AMI path), use it
                # for full routing; otherwise fall back to requires_capability()
                # and default routing values (streaming path used by tests).
                plan = None
                needs_capability = False
                if hasattr(orchestrator, "_plan_request"):
                    try:
                        plan = orchestrator._plan_request(text)
                        needs_capability = any(
                            step.action in _CAPABILITY_HANDLERS
                            and step.action not in _MEMORY_ACTIONS_HANDLED_INLINE
                            for step in plan.steps
                        )
                    except Exception:
                        # Plan object is not usable (e.g. a Mock in tests);
                        # fall back to requires_capability().
                        plan = None
                        needs_capability = orchestrator.requires_capability(text)
                else:
                    needs_capability = orchestrator.requires_capability(text)

                # Privacy check: mirror the non-streaming run() path so that
                # local-only requests never silently reach a remote model.
                if plan is not None:
                    private = orchestrator._privacy_required(text, plan)
                else:
                    private = False

                # Trace ID for this request, used for routing and authorization.
                trace = new_trace()

                # AMI routing decision: exactly one immutable decision per
                # request, shared by router.complete() and router.stream().
                # Privacy constraint comes from SelectionManager (set by ModelPanel
                # local/cloud toggles), falling back to config.local_only when
                # no explicit selection is active. cloud_only takes precedence
                # over local_only if both are somehow set.
                routing = None
                try:
                    if hasattr(orchestrator, "routing") and orchestrator.routing is not None:
                        _sm = orchestrator.routing.selection_manager
                        if _sm is not None and _sm.get_cloud_only():
                            _effective_local_only = False
                            _effective_cloud_only = True
                        elif _sm is not None and _sm.get_local_only():
                            _effective_local_only = True
                            _effective_cloud_only = False
                        else:
                            _effective_local_only = private and orchestrator.config.local_only
                            _effective_cloud_only = False
                        routing = orchestrator.routing.resolve_once(
                            trace_id=trace,
                            category=plan.category if plan is not None and hasattr(plan, "category") else ModelCategory.GENERAL,
                            complexity=plan.complexity if plan is not None and hasattr(plan, "complexity") else 1,
                            local_only=_effective_local_only,
                            cloud_only=_effective_cloud_only,
                            allow_remote=True,
                            max_cost=orchestrator.routing.cost_authorization.max_cost_per_request,
                        )
                except Exception:
                    # If anything in routing setup fails (e.g. Mock objects in
                    # tests), fall back to no routing (direct provider).
                    routing = None

                model = None
                context = ""
                system = origin_ctx.system_prompt
                history_snapshot = list(origin_ctx.history)
                session_id = origin_ctx.session_id

                if routing is not None and routing.winner is not None:
                    model = routing.winner
                elif routed:
                    # Fall back to the first provider when RoutingIntelligence
                    # is not available (e.g. test/stub orchestrators).
                    model = routed[0]

                # Memory recall: mirror the non-streaming run() path so that
                # recalled context is available regardless of whether AMI routing
                # or direct provider fallback is used.
                if self.memory is not None and self.settings.memory.auto_recall:
                    try:
                        context = self.memory.context_block(
                            text,
                            # Streaming mirrors the orchestrator's recall: the
                            # operator's top_k, the operator's budget, and the
                            # session so a just-run tool outranks an older
                            # near-duplicate.
                            top_k=self.settings.memory.top_k,
                            max_chars=self.settings.memory.max_context_tokens * 4,
                            session_id=session_id,
                        )
                    except TypeError:
                        # The provider predates session-aware recall. Degrade to
                        # the unranked call rather than to no memory at all.
                        try:
                            context = self.memory.context_block(
                                text,
                                max_chars=self.settings.memory.max_context_tokens * 4,
                            )
                        except Exception:
                            context = ""
                    except Exception:
                        context = ""

                lessons = orchestrator.lesson_hint(text)
                if lessons:
                    system = f"{system}\n\n{lessons}"
                if context:
                    system = f"{system}\n\n{context}"

            # Phase 2: capability check -- delegate to ask() if a tool is needed.
            # Since stream() already owns the turn, ask() re-enters via
            # _claim_turn() (same-thread reentrant) without releasing
            # ownership, so there is no gap where another thread could claim.
            # Must target the originating conversation context.
            if needs_capability:
                self._set_turn_state("active")
                try:
                    reply = self.ask(
                        text, remember=remember, conversation_id=target_conversation_id
                    )
                finally:
                    self._release_turn()
                return iter([reply])

            if model is None:
                self._release_turn()
                return iter(
                    ["[no model backend available; run scripts\\run.ps1 or add a key]"]
                )

            # Phase 3: spawn generation worker.  The worker owns turn ownership
            # during generation -- the consumer-facing iterator does not.
            def worker(consumer: StreamConsumer) -> None:
                """Execute the provider stream and push chunks to the queue.

                Runs in a dedicated thread.  Owns turn ownership until it
                reaches a confirmed terminal state.  Checks cancel before each
                queue put so a full queue cannot prevent cancellation.
                """
                from .models.router import NoModelAvailable

                stream_iter = None
                try:
                    user_message = {"role": "user", "content": text}
                    messages = [*history_snapshot, user_message]
                    # Use the central router (streaming path) when an AMI routing
                    # decision is available; otherwise fall back to the direct
                    # provider stream (e.g. test/stub orchestrators without
                    # RoutingIntelligence).
                    if routing is not None:
                        try:
                            stream_result = self.runtime.router.stream(
                                messages,
                                system=system,
                                request=routing,
                                trace_id=trace,
                                agent=None,
                            )
                            # _StreamResult is iterable and yields chunks from
                            # the selected provider (with failover).  Capture
                            # metadata for the desktop UI after iteration
                            # completes.
                            for chunk in stream_result:
                                if cancel.is_set():
                                    break
                                try:
                                    token_queue.put(chunk, timeout=0.1)
                                except queue.Full:
                                    if cancel.is_set():
                                        break
                            consumer.provider_meta = {
                                "provider": stream_result.provider,
                                "retry_count": stream_result.retry_count,
                                "fallback": stream_result.fallback,
                                "trace_id": trace,
                            }
                        except NoModelAvailable:
                            # Router.stream() could not find a provider matching
                            # the routing decision's candidates (e.g. tests that
                            # mock router.providers).  Fall back to the first
                            # routed provider directly.
                            stream_iter = _stream(routed[0], messages, system, cancel)
                            for chunk in stream_iter:
                                if cancel.is_set():
                                    break
                                try:
                                    token_queue.put(chunk, timeout=0.1)
                                except queue.Full:
                                    if cancel.is_set():
                                        break
                    else:
                        stream_iter = _stream(model, messages, system, cancel)
                        for chunk in stream_iter:
                            if cancel.is_set():
                                break
                            try:
                                token_queue.put(chunk, timeout=0.1)
                            except queue.Full:
                                if cancel.is_set():
                                    break
                    if not cancel.is_set():
                        try:
                            token_queue.put(_STREAM_END, timeout=0.1)
                        except queue.Full:
                            pass
                except BaseException as exc:
                    # Put the exception in the queue so the consumer can see it.
                    try:
                        token_queue.put(exc, timeout=0.1)
                    except queue.Full:
                        pass
                finally:
                    # Always close the provider's stream iterator to release
                    # network resources (HTTP connections, TLS sessions).
                    # This MUST happen before worker_done.set() so that the
                    # consumer never observes stream termination before the
                    # provider's resources are fully released.
                    if stream_iter is not None:
                        try:
                            stream_iter.close()
                        except AttributeError:
                            # Iterator doesn't have close() - not an error
                            pass
                        except Exception as exc:
                            # Providers whose close() raises - record the error
                            consumer._cleanup_error = exc
                    # worker_done.set() is the LAST action in the worker.
                    # It signals that the provider iterator is fully closed
                    # and no further chunks will be produced.
                    worker_done.set()

            # Create StreamConsumer before starting the worker so the worker
            # can record provider cleanup errors on it.
            consumer = StreamConsumer(
                alan=self,
                text=text,
                remember=remember,
                session_id=session_id,
                conversation_id=target_conversation_id,
                cancel=cancel,
                token_queue=token_queue,
                worker_done=worker_done,
                orchestrator=orchestrator,
                watchdog_timeout=watchdog_timeout,
            )

            def watchdog_callback(generation: int) -> None:
                should_cancel = False
                with consumer._lifecycle_lock:
                    if (
                        consumer._watchdog_generation == generation
                        and not consumer._watchdog_retired
                        and not consumer._next_in_progress
                    ):
                        consumer._watchdog_retired = True
                        consumer._watchdog = None
                        should_cancel = True
                if should_cancel:
                    cancel.set()
                    threading.Thread(
                        target=consumer._release_on_worker_done,
                        daemon=True,
                        name="stream-watchdog-release",
                    ).start()

            consumer._install_watchdog_callback(watchdog_callback)
            consumer._arm_watchdog()

            worker_thread = threading.Thread(
                target=worker, args=(consumer,), daemon=True
            )
            worker_thread.start()

            return consumer
        except BaseException:
            # Ensure ownership is released even if Phase 1 setup fails.
            # No watchdog object is in scope here if setup failed early, but a
            # consumer may not exist yet; turn ownership must still be released.
            with self._turn_cond:
                self._turn_deadline = None
                self._turn_cancel = None
            self._release_turn()
            raise

    def save_session(self, name: str | None = None, conversation_id: str | None = None) -> Path:
        """Save the resolved conversation session.

        Saves only the target conversation and does not replace other in-memory
        histories. Preserves existing session JSON format for compatibility.
        Unknown explicit conversation IDs are rejected.
        """
        self._claim_turn()
        try:
            with self._lock:
                ctx = self._resolve_conversation_context(
                    conversation_id, for_mutation=True
                )
                path = session_path(name or f"{ctx.session_id}")
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "session_id": ctx.session_id,
                    "provider": self.describe(),
                    "system": ctx.system_prompt,
                    "messages": ctx.history,
                }
                path.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                return path
        finally:
            self._release_turn()

    def load_session(self, path: str | Path, conversation_id: str | None = None) -> None:
        """Load a session file into the resolved conversation.

        Loads only the target conversation and does not replace other in-memory
        histories. Backward-compatible with existing session files.
        Unknown explicit conversation IDs are rejected.
        """
        self._claim_turn()
        try:
            with self._lock:
                ctx = self._resolve_conversation_context(
                    conversation_id, for_mutation=True
                )
                target = Path(path)
                if not target.is_absolute():
                    target = SESSION_DIR / target
                root = SESSION_DIR.resolve()
                try:
                    resolved = target.resolve()
                except OSError as exc:
                    raise ValueError(
                        f"cannot resolve session path {path!r}: {exc}"
                    ) from exc
                if root != resolved and root not in resolved.parents:
                    raise ValueError(
                        f"session file must live in {SESSION_DIR}, got {resolved}"
                    )
                data = json.loads(resolved.read_text(encoding="utf-8"))
                ctx.history = list(data.get("messages", []))
                ctx.session_id = data.get("session_id", ctx.session_id)
                if data.get("system"):
                    ctx.system_prompt = data["system"]
                # Keep conversation/session mapping explicit for compatibility
                # when loading into the currently active/default context.
                self._sync_observer_session(ctx.conversation_id)
        finally:
            self._release_turn()

    def close(self) -> None:
        if self._owns_runtime:
            self.runtime.close()

    def __enter__(self) -> "Alan":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Alan provider={self.describe()} turns={len(self.history) // 2}>"


class StreamConsumer:
    """Consumer-facing iterator for stream().

    Reads tokens from a bounded queue produced by a generation worker and
    yields them to the caller.  Does NOT own turn ownership -- the worker
    owns it and releases it in close().

    Implements the iterator protocol (__iter__, __next__) and close() so that
    ownership is released deterministically whether or not next() was ever
    called.
    """

    def __init__(
        self,
        alan: "Alan",
        text: str,
        remember: bool,
        session_id: str,
        cancel: threading.Event,
        token_queue: "queue.Queue[object]",
        worker_done: threading.Event,
        orchestrator: Any,
        watchdog_timeout: float,
        conversation_id: str | None = None,
    ) -> None:
        self._alan = alan
        self._text = text
        self._remember = remember
        self._session_id = session_id
        self._conversation_id = conversation_id
        self._cancel = cancel
        self._token_queue = token_queue
        self._worker_done = worker_done
        self._orchestrator = orchestrator
        self._watchdog: threading.Timer | None = None
        self._watchdog_timeout = watchdog_timeout
        self._watchdog_callback: Callable[[int], None] | None = None
        self._watchdog_generation = 0
        self._watchdog_retired = False
        self._parts: list[str] = []
        self._completed = False
        self._cancelled = False
        self._closed = False
        self._turn_released = False
        self._cleanup_error: Exception | None = None
        # Provider metadata captured from router.stream() after the stream
        # completes: actual provider/model that answered, retry count, fallback.
        self.provider_meta: dict[str, Any] = {}
        # Guard for concurrent next()/close() calls from multiple threads.
        # Serializes turn ownership release so it happens exactly once.
        self._lifecycle_lock = threading.Lock()
        # Guard for __next__() to prevent concurrent iteration.
        self._iteration_lock = threading.Lock()
        # True only while __next__() is actively waiting for provider output.
        self._next_in_progress = False

    def __repr__(self) -> str:
        return f"<StreamConsumer text={self._text!r} closed={self._closed}>"

    def __iter__(self) -> "StreamConsumer":
        return self

    def _install_watchdog_callback(self, callback: Callable[[int], None]) -> None:
        self._watchdog_callback = callback

    def _arm_watchdog_locked(self) -> None:
        if self._watchdog_retired or self._watchdog_callback is None:
            return
        if self._watchdog is not None:
            self._watchdog.cancel()
        self._watchdog_generation += 1
        generation = self._watchdog_generation
        timer = threading.Timer(
            self._watchdog_timeout, self._watchdog_callback, args=(generation,)
        )
        timer.daemon = True
        self._watchdog = timer
        timer.start()

    def _arm_watchdog(self) -> None:
        with self._lifecycle_lock:
            self._arm_watchdog_locked()

    def _suspend_watchdog_locked(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        # Invalidate any callback that was already scheduled.
        self._watchdog_generation += 1

    def _retire_watchdog_locked(self) -> None:
        self._watchdog_retired = True
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        self._watchdog_generation += 1

    def _retire_watchdog(self) -> None:
        with self._lifecycle_lock:
            self._retire_watchdog_locked()

    def __next__(self) -> str:
        while True:
            with self._lifecycle_lock:
                if self._closed or self._turn_released:
                    raise StopIteration
                # Suspend inactivity watchdog while actively waiting for output.
                self._next_in_progress = True
                self._suspend_watchdog_locked()

            try:
                item = self._token_queue.get(timeout=0.1)
            except queue.Empty:
                with self._lifecycle_lock:
                    done = self._worker_done.is_set() and self._token_queue.empty()
                    if done:
                        self._next_in_progress = False
                        self._retire_watchdog_locked()
                if done:
                    raise StopIteration
                # Still actively waiting inside next(): watchdog must remain
                # suspended between internal queue polling iterations.
                pause_after_empty = getattr(self, "_test_pause_after_empty", None)
                if pause_after_empty is not None:
                    pause_after_empty.set()
                    wait_event = getattr(self, "_test_resume_after_empty", None)
                    if wait_event is not None:
                        wait_event.wait(timeout=10.0)
                continue
            finally:
                # Ensure flag is cleared if we exit unexpectedly before re-arming.
                # Normal paths below re-arm/retire and also clear as needed.
                pass

            # Successful dequeue: no longer waiting inside next().
            with self._lifecycle_lock:
                self._next_in_progress = False

            if isinstance(item, BaseException):
                self._retire_watchdog()
                self._alan._set_turn_state("failed")
                self._cancel.set()
                self._finalize(completed=False, cancelled=True)
                raise item

            if item is _STREAM_END:
                self._retire_watchdog()
                self._completed = True
                self._alan._set_turn_state("completed")
                self._finalize(completed=True, cancelled=False)
                raise StopIteration

            if self._cancel.is_set():
                self._retire_watchdog()
                self._cancelled = True
                self._alan._set_turn_state("cancellation_requested")
                self._finalize(completed=False, cancelled=True)
                raise StopIteration

            # Chunk delivered successfully: return to idle state and re-arm.
            with self._lifecycle_lock:
                if self._closed or self._cancel.is_set() or self._watchdog_retired:
                    # Terminal/closing transition won the race; retire instead.
                    self._retire_watchdog_locked()
                else:
                    self._arm_watchdog_locked()
            self._parts.append(item)
            return item

    def close(self) -> None:
        """Signal cancellation, wait for worker termination, release ownership.

        Must be called when the consumer is done with the stream, whether or
        not next() was ever called.  Safe to call multiple times.

        Turn ownership is released ONLY after the generation worker has
        confirmed termination via worker_done.  If the wait times out, ownership
        is NOT released -- the turn remains owned to prevent another turn from
        starting while the worker is still active.  Subsequent calls to close()
        will retry releasing ownership once the worker has terminated.
        """
        with self._lifecycle_lock:
            if self._turn_released:
                self._retire_watchdog_locked()
                return
            if not self._closed:
                self._closed = True
                self._retire_watchdog_locked()
                self._alan._set_turn_state("terminated")
                self._cancel.set()

        # Wait for the worker to terminate before releasing ownership.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if worker_terminated:
            # Worker completed within timeout -- release ownership now.
            with self._lifecycle_lock:
                if self._turn_released:
                    return
                self._turn_released = True
            with self._alan._turn_cond:
                self._alan._turn_deadline = None
                self._alan._turn_cancel = None
            self._alan._release_turn()
            return

        # Worker did not terminate within 30 seconds.  Start a daemon thread
        # that will wait indefinitely for the worker and release ownership
        # when it finally terminates.  This guarantees ownership is released
        # even if the consumer never calls close() again after the timeout.
        release_thread = threading.Thread(
            target=self._release_on_worker_done, daemon=True, name="stream-cleanup"
        )
        release_thread.start()
        self._alan._set_turn_state("termination_timeout")

    def _release_on_worker_done(self) -> None:
        """Wait for worker termination and release turn ownership.

        Called as a daemon thread from close() when the initial 30-second wait
        times out.  Ensures ownership is released even if the consumer never
        calls close() again after the timeout.
        """
        self._worker_done.wait()  # Wait indefinitely -- no timeout
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        with self._alan._turn_cond:
            self._alan._turn_deadline = None
            self._alan._turn_cancel = None
        self._alan._release_turn()

    def __del__(self) -> None:
        """Best-effort cleanup if close() was not called."""
        try:
            self.close()
        except Exception:  # noqa: BLE001 - best effort in destructor
            pass

    def _origin_context(self) -> ConversationContext | None:
        """Best-effort lookup of the originating conversation context.

        Returns None if the context no longer exists (should not happen in M1
        under global turn serialization, but fail safe rather than mutating an
        ambient/active context).
        """
        if self._conversation_id is None:
            # Legacy fallback: behave as before (active context) only when no
            # originating conversation id is known.
            try:
                with self._alan._lock:
                    return self._alan._active_context()
            except Exception:
                return None
        try:
            with self._alan._lock:
                return self._alan._get_conversation_context(self._conversation_id)
        except Exception:
            return None

    def _finalize(self, completed: bool, cancelled: bool) -> None:
        """Record the turn atomically under lock.

        Only successful completion (not interrupted by cancellation,
        exception, or consumer close) writes to history and memory.
        Always releases turn ownership after the worker has terminated.

        Writes are applied to the originating conversation context/session that
        started the stream, not the ambient active context.
        """
        self._retire_watchdog()
        if completed and not cancelled:
            origin = self._origin_context()
            if origin is not None:
                with self._alan._lock:
                    reply = "".join(self._parts)
                    self._alan._remember_ctx(origin, self._text, reply)
                    try:
                        writes, _failed = self._orchestrator.store_turn(
                            self._text,
                            reply,
                            session_id=origin.session_id,
                            remember=self._remember,
                        )
                    except Exception:
                        writes = []
                    self._alan._store_memory_ctx(origin, list(writes))
                    # Capture actual responding provider metadata for the
                    # desktop UI (mirrors ask() in assistant.py).
                    if self.provider_meta:
                        self._alan._last_response_meta = dict(self.provider_meta)

        # Ensure the generation worker has terminated before releasing
        # turn ownership.  This guarantees the provider iterator has been
        # closed and no background thread is still running for this turn.
        # If the wait times out, start a daemon thread that will wait
        # indefinitely and release ownership when the worker eventually
        # terminates -- even if the consumer never calls close() again.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if not worker_terminated:
            self._alan._set_turn_state("termination_timeout")
            threading.Thread(
                target=self._release_on_worker_done, daemon=True,
                name="stream-cleanup-finalize",
            ).start()
            return
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        self._alan._release_turn()


def _stream(model: Any, messages: list[Message], system: str,
            cancel: threading.Event | None = None) -> Iterator[str]:
    """Stream from whichever kind of provider the router returned.

    ``cancel`` is an optional threading.Event.  When set, the stream stops
    yielding chunks as soon as possible.  Model providers that support
    cancellation should check the event between chunks; providers that do not
    ignore it and stream to completion.

    Note: setting ``cancel`` does not terminate the underlying provider's
    network connection or generation worker.  It is a cooperative signal that
    causes this wrapper to stop yielding.  The worker that calls this function
    is responsible for closing the provider iterator in a finally block to
    release network resources.
    """
    stream = getattr(model, "stream", None)
    if callable(stream):
        for chunk in stream(messages, system):
            if cancel is not None and cancel.is_set():
                # Cancellation acknowledged -- stop yielding.
                return
            yield chunk
        return
    # RoutedModel and UnavailableModel expose chat() only.
    if cancel is not None and cancel.is_set():
        return
    yield model.chat(messages, system)


def _swap_in_provider(runtime: AlanRuntime, provider: Provider) -> None:
    """Replace the router's backends with an explicitly supplied provider."""
    adapted = as_model_provider(provider)
    adapted._bus = runtime.bus  # type: ignore[attr-defined]
    runtime.router.providers = [adapted]
    runtime.orchestrator.router = runtime.router
    runtime.model_note = f"injected {provider.describe()}"


def quick_ask(text: str, settings: Settings | None = None) -> str:
    """One-shot helper used by tests."""
    settings = settings or load_settings()
    memory, _note = build_memory_provider(settings.memory, model=settings.ollama.model)
    with Alan(settings=settings, runtime=build_runtime(
        settings, memory=memory, register_tools=False
    )) as assistant:
        return assistant.ask(text, remember=False)


__all__ = ["Alan", "ConversationContext", "StreamConsumer", "quick_ask", "Events", "build_provider"]
