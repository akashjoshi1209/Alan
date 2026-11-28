"""Model routing.

Brief section 9: Alan must not hard-code one model. The router picks by task,
privacy, the operator's ranking and local availability.

Three rules drive the selection, in this order:

1. **Privacy is a filter, not a score.** If the caller needs local-only, a
   remote model is never *considered* -- not ranked lower, never listed. Same
   for ``allow_remote = False``, which previously only happened to work because
   nothing ever set it to ``False``.
2. **Rank, then choose.** Eligible models are ordered by ``eligible()``:
   explicit preference, then whether the model claims the task, then the
   operator's ``priority`` from settings.toml, and only then locality.
   Priority is consulted on every request regardless of complexity -- it used to
   apply only at ``complexity >= 4`` while Alan's plans score 1-3, and the local
   tie-break sat *above* it, so a cloud model could not win at any complexity.
   A key in ``config/.env`` was therefore ignored by construction, which looks
   exactly like an invalid key from the operator's side.
3. **Degrade, don't fail.** If the best model errors, the router falls back to
   the next eligible one, within a bounded number of attempts (brief 15).

``RoutingRequest.complexity`` is kept for the trace and the progress line; it no
longer gates selection, because gating it made the ranking a function of a
number that had nothing to do with which model should answer.
"""

from __future__ import annotations

import enum
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterator, Sequence

from ..interfaces.model import ModelCategory, ModelProvider
from ..interfaces.types import redact
from ..llm.base import _is_connect_timeout
from .provider_registry import (
    ModelRef,
    PreparedRoutingDecision,
    ProviderProfile,
    RoutingCandidate,
)


class NoModelAvailable(RuntimeError):
    """No eligible backend for the request."""


class CircuitState(enum.Enum):
    """Circuit breaker states for a provider."""

    CLOSED = "closed"       # Normal operation: requests go through.
    OPEN = "open"           # Too many failures: requests are skipped.
    HALF_OPEN = "half_open" # Cooling down: allow one trial request.


@dataclass
class RoutingRequest:
    """What the caller needs from a model.

    ``prefer`` may be either a provider name (for provider-only selection) or
    ``provider_id:model_id`` (for exact model selection).
    """

    prompt_tokens: int = 0
    category: ModelCategory = ModelCategory.GENERAL
    local_only: bool = False
    #: Privacy is a filter: ``allow_remote = False`` removes every remote
    #: provider from consideration entirely, exactly as ``local_only`` does.
    #: Set together they are redundant; set alone, ``allow_remote = False``
    #: is the narrower "this specific call must not leave the machine".
    allow_remote: bool = True
    max_latency_ms: float = 0.0
    complexity: int = 1
    prefer: str = ""
    #: Maximum cost per request (None = no operator-imposed cap).
    max_cost: float | None = None
    #: Trace ID for request-scoped identity and authorization.
    trace_id: str | None = None
    #: Selection mode: "exact_model", "provider_only", or "automatic".
    selection_mode: str = "automatic"


@dataclass
class Attempt:
    """One try at a model, recorded so a trace can explain the choice."""

    provider: str
    model: str
    ok: bool
    error: str = ""
    duration_ms: float = 0.0
    retry_count: int = 0

    def to_dict(self) -> dict[str]:
        return {
            "provider": self.provider,
            "model": self.model,
            "ok": self.ok,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 1),
            "retry_count": self.retry_count,
        }


@dataclass
class ModelRouter:
    """Selects and, if necessary, fails over between model providers."""

    providers: list[ModelProvider] = field(default_factory=list)
    max_attempts: int = 3
    attempts: list[Attempt] = field(default_factory=list)
    #: The event bus every provider reports through, unless the provider
    #: carries its own. Set by the composition root after construction.
    bus: Any = None
    #: Circuit breaker: providers with this many consecutive failures are
    #: skipped until they succeed again or cooldown expires. 0 disables.
    circuit_breaker_threshold: int = 3
    #: How long (seconds) an OPEN circuit stays open before HALF_OPEN allows
    #: a single trial request. 0 disables time-based recovery.
    circuit_breaker_cooldown: float = 30.0
    #: Base delay in seconds between retries within a single provider attempt.
    #: Doubles on each retry. 0 disables retries within a provider.
    retry_delay: float = 1.0
    #: Optional live AMI projections. The composition root attaches them so a
    #: prepared decision cannot bypass explicit VISION gating at execution time.
    provider_registry: Any = None
    model_registry: Any = None
    capability_manager: Any = None
    cost_authorization: Any = None
    #: Per-provider circuit breaker state, guarded by _breaker_lock.
    _breaker_states: dict[str, dict] = field(default_factory=dict)
    _breaker_lock: threading.RLock = field(default_factory=threading.RLock)

    # -- registration --------------------------------------------------
    def add(self, provider: ModelProvider) -> ModelProvider:
        self.providers.append(provider)
        with self._breaker_lock:
            self._breaker_states[provider.name] = {
                "state": CircuitState.CLOSED,
                "failures": 0,
                "opened_at": 0.0,
            }
        return provider

    def _bus_for(self, provider: ModelProvider) -> Any:
        """The bus a provider should emit into: its own, else the router's."""
        return getattr(provider, "_bus", None) or self.bus

    def _breaker_record_success(self, provider_name: str) -> None:
        """Record a successful call: reset breaker to CLOSED."""
        with self._breaker_lock:
            bs = self._breaker_states.get(provider_name)
            if bs is None:
                bs = {
                    "state": CircuitState.CLOSED,
                    "failures": 0,
                    "opened_at": 0.0,
                }
                self._breaker_states[provider_name] = bs
            if bs["state"] != CircuitState.CLOSED:
                bs["state"] = CircuitState.CLOSED
                bs["failures"] = 0
                bs["opened_at"] = 0.0
                if self.bus is not None:
                    from ..core.events import Events

                    self.bus.emit(
                        Events.MODEL_FINISHED,
                        model=provider_name,
                        note="circuit_breaker_closed",
                    )

    def _breaker_record_failure(self, provider_name: str) -> None:
        """Record a failed call: trip breaker if threshold reached."""
        with self._breaker_lock:
            bs = self._breaker_states.get(provider_name)
            if bs is None:
                bs = {
                    "state": CircuitState.CLOSED,
                    "failures": 0,
                    "opened_at": 0.0,
                }
                self._breaker_states[provider_name] = bs
            # In HALF_OPEN, any failure trips back to OPEN immediately.
            if bs["state"] == CircuitState.HALF_OPEN:
                bs["state"] = CircuitState.OPEN
                bs["failures"] += 1
                bs["opened_at"] = time.monotonic()
                if self.bus is not None:
                    from ..core.events import Events

                    self.bus.emit(
                        Events.MODEL_FAILED,
                        model=provider_name,
                        note="circuit_breaker_opened",
                    )
                return
            bs["failures"] += 1
            if (
                self.circuit_breaker_threshold > 0
                and bs["failures"] >= self.circuit_breaker_threshold
            ):
                bs["state"] = CircuitState.OPEN
                bs["opened_at"] = time.monotonic()
                if self.bus is not None:
                    from ..core.events import Events

                    self.bus.emit(
                        Events.MODEL_FAILED,
                        model=provider_name,
                        note="circuit_breaker_opened",
                    )

    # -- selection ------------------------------------------------------
    def eligible(self, request: RoutingRequest) -> list[ModelProvider]:
        """Every provider that may answer, best first.

        Scoring is a tuple compared lexicographically, so each field is a tier
        that only matters when every field above it ties:

            (preference, specialism, operator priority, locality)

        ``prefer`` (-100) wins outright, then a model that claims the task
        category, then the operator's ``priority`` from settings, and only then
        a local model edges out an identical remote one. Privacy never enters
        the score -- it is a filter applied before any of this (see the module
        docstring), so a local-only request cannot surface a remote model no
        matter how it scores.
        """
        scored: list[tuple[tuple[int, int, int, int], ModelProvider]] = []
        now = time.monotonic()
        for provider in self.providers:
            # Circuit breaker: check state under lock.
            with self._breaker_lock:
                bs = self._breaker_states.get(provider.name)
                if bs is None:
                    bs = {
                        "state": CircuitState.CLOSED,
                        "failures": 0,
                        "opened_at": 0.0,
                    }
                    self._breaker_states[provider.name] = bs
                state = bs["state"]
                if state == CircuitState.OPEN:
                    # Check cooldown: move to HALF_OPEN if cooldown expired.
                    if (
                        self.circuit_breaker_cooldown > 0
                        and now - bs["opened_at"] >= self.circuit_breaker_cooldown
                    ):
                        bs["state"] = CircuitState.HALF_OPEN
                        state = CircuitState.HALF_OPEN
                        if self.bus is not None:
                            from ..core.events import Events

                            self.bus.emit(
                                Events.MODEL_FAILED,
                                model=provider.describe(),
                                note="circuit_breaker_half_open",
                            )
                    else:
                        continue  # Still OPEN: skip this provider.
                elif state == CircuitState.HALF_OPEN:
                    pass  # Allow one trial request.

            ok, _reason = provider.available()
            if not ok:
                continue
            # A remote provider is eligible only when the request allows
            # remote at all. Both filters are checked here, once, rather than
            # left to the caller to remember.
            if not provider.local and (request.local_only or not request.allow_remote):
                continue
            # VISION is a hard capability, not a specialism score. Image input
            # is not something a text model can "mostly" do: an inferred or
            # mistaken claim would send screenshot bytes to a backend that
            # ignores them and still return a plausible-looking reply.
            if request.category == ModelCategory.VISION and not provider.supports(
                ModelCategory.VISION
            ):
                continue
            prefer = -100 if request.prefer and provider.name == request.prefer else 0
            specialist = 0 if provider.supports(request.category) else 10
            score = (
                prefer,
                specialist,
                provider.priority(),
                -1 if provider.local else 0,
            )
            scored.append((score, provider))
        scored.sort(key=lambda pair: pair[0])
        return [provider for _score, provider in scored]

    # -- routing decision -------------------------------------------------
    def route(self, request: RoutingRequest) -> ModelProvider:
        """The single best provider for this request.

        Raises :class:`NoModelAvailable` when nothing is eligible, because a
        caller asking to route wants a model -- a silent fallback would be a
        lie about which model answered.
        """
        candidates = self.eligible(request)
        if not candidates:
            raise NoModelAvailable(
                "No model satisfies this request (category="
                f"{request.category}, local_only={request.local_only}). "
                "Start Ollama or add an API key in config/.env."
            )
        return candidates[0]

    def explain(self, request: RoutingRequest) -> str:
        """A human-readable ranking, for ``alan models`` and diagnostics."""
        rows: list[str] = []
        for provider in self.eligible(request):
            ok, reason = provider.available()
            rows.append(
                f"- {provider.describe():34} local={str(provider.local):5} "
                f"categories={','.join(sorted(c.value for c in provider.categories))}"
            )
        return "\n".join(rows) or "no eligible model"

    # -- generation -----------------------------------------------------
    def complete(
        self,
        messages: Sequence[dict],
        system: str | None = None,
        request: RoutingRequest | PreparedRoutingDecision | None = None,
        trace_id: str | None = None,
        agent: str | None = None,
    ) -> tuple[str, ModelProvider, dict]:
        """Generate a reply, failing over between eligible providers.

        Returns ``(reply, provider, meta)`` so the caller knows *which* model
        answered and how: ``meta`` contains ``retry_count`` (total retries
        across all providers), ``fallback`` (whether a later candidate was
        used), and ``attempts`` (list of attempt dicts).

        Each provider is tried at most ``max_attempts`` times in total across
        the candidate list, so one broken backend cannot turn a single request
        into an unbounded retry loop (brief 15). Within each provider attempt,
        transient failures (connect timeouts, temporary errors) are retried
        with exponential backoff before failing over to the next candidate.
        The failure that ends the request names every candidate tried and the
        last error, redacted.

        If ``request`` is a :class:`PreparedRoutingDecision`, it is consumed
        directly and eligibility is *not* recomputed.  If it is a
        :class:`RoutingRequest` (or None), a fresh :class:`PreparedRoutingDecision`
        is constructed internally for backward compatibility.
        """
        # Imported lazily: core.events pulls in interfaces.types, and this
        # module is imported by core.orchestrator. A module-scope import would
        # close that loop at import time.
        import time

        from ..core.events import Events

        # Attempt history is request-scoped: clear any attempts from prior
        # requests on this router instance so the trace only reflects this call.
        self.attempts.clear()

        # Resolve the routing decision once.
        if isinstance(request, PreparedRoutingDecision):
            prepared = request
            trace_id = prepared.trace_id
        else:
            req = request or RoutingRequest()
            trace_id = trace_id or req.trace_id
            # Build a PreparedRoutingDecision from the legacy RoutingRequest.
            from .routing_intelligence import RoutingIntelligence

            # We need the full routing intelligence to build a proper decision,
            # but for backward compatibility we construct a minimal decision
            # from the RoutingRequest fields.
            candidates = self.eligible(req)[: max(1, self.max_attempts)]
            if not candidates:
                raise NoModelAvailable("No model available for this request.")

            # Build simple candidates without full scoring for backward compat
            from .provider_registry import RoutingCandidate

            scored_candidates = []
            for provider in candidates:
                profile = None
                model_profile = None
                # Try to find matching profiles from registries if available
                score = (
                    -100 if req.prefer and provider.name == req.prefer else 0,
                    0 if provider.supports(req.category) else 10,
                    provider.priority(),
                    -1 if provider.local else 0,
                )
                scored_candidates.append(
                    RoutingCandidate(
                        provider_id=provider.name,
                        model_id=provider.model,
                        provider_profile=profile,
                        model_profile=model_profile,
                        score=score,
                    )
                )

            prepared = PreparedRoutingDecision(
                trace_id=trace_id or "",
                requested_model=None,
                selection_mode=req.selection_mode,
                eligible_candidates=tuple(scored_candidates),
                winner=scored_candidates[0] if scored_candidates else None,
                local_only=req.local_only,
                cloud_only=False,
                allow_remote=req.allow_remote,
                max_cost=req.max_cost,
                authorization=None,
                category=req.category,
                complexity=req.complexity,
                explanation="legacy routing",
            )

        # Now consume the prepared decision. Re-check the hard VISION gate at
        # the execution boundary: prepared decisions must never become a bypass.
        candidates = [
            candidate
            for candidate in prepared.eligible_candidates[: max(1, self.max_attempts)]
            if self._vision_candidate_allowed(prepared.category, candidate)
        ]
        if not candidates:
            if prepared.category == ModelCategory.VISION:
                raise NoModelAvailable(
                    "No vision-capable model available for this request."
                )
            raise NoModelAvailable("No model available for this request.")

        last_error: Exception | None = None
        failed: list[str] = []
        total_retries = 0
        fallback = False
        for idx, candidate in enumerate(candidates):
            provider = self._provider_by_name(candidate.provider_id)
            if provider is None:
                continue
            # Revalidate cost authorization before each paid provider attempt.
            # A refused grant skips this provider; if all candidates are
            # refused, NoModelAvailable is raised below.
            if self.cost_authorization is not None:
                _cand_profile = candidate.model_profile
                if (
                    _cand_profile is not None
                    and _cand_profile.model_locality != "local"
                ):
                    if not self.cost_authorization.revalidate(
                        prepared.trace_id, prepared.max_cost
                    ):
                        continue
            started = time.perf_counter()
            bus = self._bus_for(provider)
            reply, provider_error, retry_count = self._try_provider(
                provider,
                messages,
                system,
                trace_id=trace_id,
                agent=agent,
                bus=bus,
                started=started,
            )
            total_retries += retry_count
            if reply is not None:
                # Success: breaker already reset by _try_provider.
                # We fell back if we didn't use the first eligible candidate.
                if idx > 0:
                    fallback = True
                meta = {
                    "retry_count": total_retries,
                    "fallback": fallback,
                    "attempts": [a.to_dict() for a in self.attempts],
                }
                if bus is not None:
                    bus.emit(
                        Events.MODEL_COMPLETED,
                        trace_id=trace_id,
                        agent=agent,
                        model=provider.describe(),
                        duration_ms=(time.perf_counter() - started) * 1000,
                        retry_count=total_retries,
                        fallback=fallback,
                    )
                return reply, provider, meta
            # Failure: breaker already recorded by _try_provider.
            if provider_error is not None:
                failed.append(f"{provider.describe()}: {provider_error}")
        raise NoModelAvailable(
            "No model completed the request. "
            f"{len(candidates)} candidate(s) tried: " + "; ".join(failed)
            + (f". Last error: {redact(str(last_error))}" if last_error else "")
        )

    def _provider_by_name(self, provider_name: str) -> ModelProvider | None:
        """Find a registered provider by name."""
        for provider in self.providers:
            if provider.name == provider_name:
                return provider
        return None

    def _vision_candidate_allowed(
        self, category: ModelCategory, candidate: RoutingCandidate
    ) -> bool:
        """Re-check VISION eligibility immediately before execution.

        A ``PreparedRoutingDecision`` is immutable and normally consumed as-is,
        but an old or externally supplied decision must not be able to smuggle
        image input to a text-only provider. This check repeats only the hard
        capability gate; it never changes ranking and never falls back.
        """
        if category != ModelCategory.VISION:
            return True

        provider = self._provider_by_name(candidate.provider_id)
        if provider is None or not provider.supports(ModelCategory.VISION):
            return False

        capabilities = self.capability_manager
        if capabilities is None:
            return True
        if not capabilities.provider_supports(candidate.provider_id, ["vision"]):
            return False

        model_profile = candidate.model_profile
        if model_profile is None and self.model_registry is not None:
            for profile in self.model_registry.by_provider(candidate.provider_id):
                if profile.model_id == candidate.model_id:
                    model_profile = profile
                    break
        # With AMI projections attached, an unresolved model is UNKNOWN, not a
        # licence to send image input. A prepared decision must name a model
        # whose exact declaration (or validated override) says VISION.
        if model_profile is None:
            return False
        return capabilities.model_supports(model_profile.stable_id, ["vision"])

    def _try_provider(
        self,
        provider: ModelProvider,
        messages: Sequence[dict],
        system: str | None,
        trace_id: str | None,
        agent: str | None,
        bus: Any,
        started: float,
    ) -> tuple[str | None, str | None, int]:
        """Attempt one provider, retrying transient failures with backoff.

        Returns ``(reply, error_message, retry_count)``. On success, ``reply``
        is the reply string, ``error_message`` is ``None``, and ``retry_count``
        is how many retries happened within this provider. On failure, ``reply``
        is ``None`` and ``error_message`` describes why the provider failed.
        Appends attempt records and emits bus events for observability.
        """
        # Imported lazily: core.events pulls in interfaces.types, and this
        # module is imported by core.orchestrator. A module-scope import would
        # close that loop at import time.
        from ..core.events import Events

        last_error: Exception | None = None
        delay = self.retry_delay
        retry_count = 0
        for attempt in range(max(1, self.max_attempts)):
            attempt_started = time.perf_counter()
            try:
                if bus is not None:
                    bus.emit(
                        Events.MODEL_STARTED,
                        trace_id=trace_id,
                        agent=agent,
                        model=provider.describe(),
                    )
                reply = provider.chat(messages, system)
                elapsed = (time.perf_counter() - attempt_started) * 1000
                self.attempts.append(
                    Attempt(provider.name, provider.model, True, "", elapsed,
                            retry_count=retry_count)
                )
                if bus is not None:
                    bus.emit(
                        Events.MODEL_FINISHED,
                        trace_id=trace_id,
                        agent=agent,
                        model=provider.describe(),
                        duration_ms=elapsed,
                        retry_count=retry_count,
                    )
                self._breaker_record_success(provider.name)
                return reply, None, retry_count
            except Exception as exc:
                last_error = exc
                elapsed = (time.perf_counter() - attempt_started) * 1000
                retry_count += 1
                self.attempts.append(
                    Attempt(
                        provider.name,
                        provider.model,
                        False,
                        f"{type(exc).__name__}: {exc}",
                        elapsed,
                        retry_count=retry_count,
                    )
                )
                if bus is not None:
                    bus.emit(
                        Events.MODEL_FAILED,
                        trace_id=trace_id,
                        agent=agent,
                        model=provider.describe(),
                        error=redact(str(exc)),
                        retry_count=retry_count,
                    )
                # Decide whether to retry within this provider or give up.
                if attempt < max(1, self.max_attempts) - 1 and self.retry_delay > 0:
                    # Only retry on transient failures: connect timeouts and
                    # read timeouts are retried; authentication errors and
                    # other permanent failures are not.
                    if not _is_retryable(exc):
                        break
                    time.sleep(delay)
                    delay *= 2.0
        # Provider exhausted all attempts: record failure in breaker.
        self._breaker_record_failure(provider.name)
        return None, str(last_error or "unknown error"), retry_count

    def stream(
        self,
        messages: Sequence[dict],
        system: str | None = None,
        request: RoutingRequest | PreparedRoutingDecision | None = None,
        trace_id: str | None = None,
        agent: str | None = None,
    ) -> Iterator[str]:
        """Generate a streaming reply, failing over between eligible providers.

        Yields text chunks from the first provider that successfully begins
        streaming.  Retries transient failures within a provider before the
        first chunk is emitted.  If a provider fails after partial output has
        been yielded, the remaining chunks are lost -- stream failover cannot
        recover mid-generation because partial output may already have been
        consumed by the caller.

        If no provider is available, :class:`NoModelAvailable` is raised
        before the first yield.

        The returned iterator carries ``provider``, ``retry_count``, and
        ``fallback`` attributes for callers that need per-response metadata.

        If ``request`` is a :class:`PreparedRoutingDecision`, it is consumed
        directly and eligibility is *not* recomputed.  If it is a
        :class:`RoutingRequest` (or None), a fresh :class:`PreparedRoutingDecision`
        is constructed internally for backward compatibility.
        """
        # Imported lazily: core.events pulls in interfaces.types, and this
        # module is imported by core.orchestrator. A module-scope import would
        # close that loop at import time.
        import time

        from ..core.events import Events

        # Attempt history is request-scoped: clear any attempts from prior
        # requests on this router instance so the trace only reflects this call.
        self.attempts.clear()

        # Resolve the routing decision once.
        if isinstance(request, PreparedRoutingDecision):
            prepared = request
            trace_id = prepared.trace_id
        else:
            req = request or RoutingRequest()
            trace_id = trace_id or req.trace_id
            # Build a PreparedRoutingDecision from the legacy RoutingRequest.
            from .routing_intelligence import RoutingIntelligence

            candidates = self.eligible(req)[: max(1, self.max_attempts)]
            if not candidates:
                raise NoModelAvailable("No model available for this request.")

            from .provider_registry import RoutingCandidate

            scored_candidates = []
            for provider in candidates:
                score = (
                    -100 if req.prefer and provider.name == req.prefer else 0,
                    0 if provider.supports(req.category) else 10,
                    provider.priority(),
                    -1 if provider.local else 0,
                )
                scored_candidates.append(
                    RoutingCandidate(
                        provider_id=provider.name,
                        model_id=provider.model,
                        provider_profile=None,
                        model_profile=None,
                        score=score,
                    )
                )

            prepared = PreparedRoutingDecision(
                trace_id=trace_id or "",
                requested_model=None,
                selection_mode=req.selection_mode,
                eligible_candidates=tuple(scored_candidates),
                winner=scored_candidates[0] if scored_candidates else None,
                local_only=req.local_only,
                cloud_only=False,
                allow_remote=req.allow_remote,
                max_cost=req.max_cost,
                authorization=None,
                category=req.category,
                complexity=req.complexity,
                explanation="legacy routing",
            )

        # Now consume the prepared decision. Re-check the hard VISION gate at
        # the execution boundary: prepared decisions must never become a bypass.
        candidates = [
            candidate
            for candidate in prepared.eligible_candidates[: max(1, self.max_attempts)]
            if self._vision_candidate_allowed(prepared.category, candidate)
        ]
        if not candidates:
            if prepared.category == ModelCategory.VISION:
                raise NoModelAvailable(
                    "No vision-capable model available for this request."
                )
            raise NoModelAvailable("No model available for this request.")

        import time

        from ..core.events import Events

        # Mutable metadata container shared by the generator and the result
        # wrapper, so the caller sees the actual provider used after failover.
        meta = {"provider": candidates[0].provider_id, "retry_count": 0, "fallback": False}

        def _gen():
            for idx, candidate in enumerate(candidates):
                provider = self._provider_by_name(candidate.provider_id)
                if provider is None:
                    continue
                # Revalidate cost authorization before each paid provider attempt.
                if self.cost_authorization is not None:
                    _cand_profile = candidate.model_profile
                    if (
                        _cand_profile is not None
                        and _cand_profile.model_locality != "local"
                    ):
                        if not self.cost_authorization.revalidate(
                            prepared.trace_id, prepared.max_cost
                        ):
                            continue
                if idx > 0:
                    meta["fallback"] = True
                meta["provider"] = provider.describe()
                bus = self._bus_for(provider)
                started = time.perf_counter()
                retry_count = 0
                stream_iter = None
                # Retry getting the stream iterator within this provider.
                for attempt in range(max(1, self.max_attempts)):
                    try:
                        if bus is not None and attempt == 0:
                            bus.emit(
                                Events.MODEL_STARTED,
                                trace_id=trace_id,
                                agent=agent,
                                model=provider.describe(),
                            )
                        stream_iter = provider.stream(messages, system)
                        break
                    except Exception as exc:
                        retry_count += 1
                        meta["retry_count"] += 1
                        elapsed = (time.perf_counter() - started) * 1000
                        self.attempts.append(
                            Attempt(
                                provider.name,
                                provider.model,
                                False,
                                f"{type(exc).__name__}: {exc}",
                                elapsed,
                                retry_count=retry_count,
                            )
                        )
                        if bus is not None:
                            bus.emit(
                                Events.MODEL_FAILED,
                                trace_id=trace_id,
                                agent=agent,
                                model=provider.describe(),
                                error=redact(str(exc)),
                                retry_count=retry_count,
                            )
                        if attempt < max(1, self.max_attempts) - 1 and self.retry_delay > 0:
                            if not _is_retryable(exc):
                                break
                            time.sleep(self.retry_delay * (2 ** (attempt)))
                        continue
                if stream_iter is None:
                    # Provider failed before yielding anything; try next.
                    self._breaker_record_failure(provider.name)
                    continue

                # Provider started successfully: try to yield chunks.
                # If we fail before yielding any chunk, fall over to the next
                # provider. If we fail mid-stream, we cannot recover.
                yielded_any = False
                try:
                    for chunk in stream_iter:
                        yielded_any = True
                        yield chunk
                except Exception as exc:
                    # Failed mid-stream or before first chunk.
                    elapsed = (time.perf_counter() - started) * 1000
                    self.attempts.append(
                        Attempt(
                            provider.name,
                            provider.model,
                            False,
                            f"{type(exc).__name__}: {exc}",
                            elapsed,
                            retry_count=retry_count,
                        )
                    )
                    if bus is not None:
                        bus.emit(
                            Events.MODEL_FAILED,
                            trace_id=trace_id,
                            agent=agent,
                            model=provider.describe(),
                            error=redact(str(exc)),
                            retry_count=retry_count,
                        )
                    self._breaker_record_failure(provider.name)
                    if not yielded_any:
                        # No chunks were emitted yet: try the next provider.
                        continue
                    # Chunks were already emitted: cannot recover mid-stream.
                    return

                # Success.
                elapsed = (time.perf_counter() - started) * 1000
                self.attempts.append(
                    Attempt(provider.name, provider.model, True, "", elapsed,
                            retry_count=retry_count)
                )
                if bus is not None:
                    bus.emit(
                        Events.MODEL_FINISHED,
                        trace_id=trace_id,
                        agent=agent,
                        model=provider.describe(),
                        duration_ms=elapsed,
                        retry_count=retry_count,
                    )
                self._breaker_record_success(provider.name)
                return

            raise NoModelAvailable(
                "No model completed the streaming request. "
                f"{len(candidates)} candidate(s) tried."
            )

        result = _StreamResult(_gen(), meta)
        return result


class _StreamResult:
    """Wraps a streaming generator with provider metadata.

    Yields chunks from the wrapped generator while exposing
    ``provider``, ``retry_count``, and ``fallback`` attributes that reflect
    the actual provider used (after any failover).
    """

    def __init__(self, generator, meta):
        self._gen = generator
        self._meta = meta

    @property
    def provider(self):
        return self._meta["provider"]

    @property
    def retry_count(self):
        return self._meta["retry_count"]

    @property
    def fallback(self):
        return self._meta["fallback"]

    def __iter__(self):
        return self._gen

    def __next__(self):
        return next(self._gen)


def _is_retryable(exc: Exception) -> bool:
    """Return True if *exc* is a transient error worth retrying.

    Connect timeouts and read timeouts are retried because they are typically
    caused by temporary network conditions, not by the request itself.
    Authentication errors, invalid requests, and other permanent failures are
    not retried.
    """
    if _is_connect_timeout(exc):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    # Read timeout markers from common HTTP clients.
    read_timeout_markers = (
        "read timeout",
        "readtimedout",
        "timed out",
        "connection reset",
        "connection refused",
    )
    return any(marker in text for marker in read_timeout_markers)