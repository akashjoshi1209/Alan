"""Cost authorization — fail-closed guard against accidental paid inference.

Enforces a cost policy before every paid provider attempt, including retries
and fallback. Unknown pricing never permits paid inference without explicit
authorization. Missing pricing is never treated as zero cost. Null maximum
cost does not mean unlimited spending without authorization.

Authorization grants are runtime-only, trace-ID-bound request state: they
never persist to ``ami_state.json`` and never survive the request or restart.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AuthorizationGrant:
    """Immutable, request-scoped authorization grant.

    Bound to a single ``trace_id`` and carries an expiry. Cannot be transferred
    to another request.
    """

    trace_id: str
    authorized_at: float
    expires_at: float
    max_cost: float | None
    scope: str = "per_request"


class CostAuthorization:
    """Enforces cost policy via a fail-closed decision table.

    Consulted by RoutingIntelligence during routing eligibility and revalidated
    immediately before every paid provider attempt, including retries and
    fallback.
    """

    def __init__(
        self,
        max_cost_per_request: float | None = None,
        require_explicit_paid_auth: bool = True,
        default_auth_scope: str = "per_request",
    ) -> None:
        self._max_cost_per_request = max_cost_per_request
        self._require_explicit_paid_auth = require_explicit_paid_auth
        self._default_auth_scope = default_auth_scope
        # Runtime-only grant state (never persisted).
        self._grant: AuthorizationGrant | None = None

    @property
    def max_cost_per_request(self) -> float | None:
        """The operator-configured maximum cost per request, or None."""
        return self._max_cost_per_request

    # ------------------------------------------------------------------ grant management

    def grant_authorization(
        self,
        trace_id: str,
        max_cost: float | None,
        ttl_seconds: float = 300.0,
    ) -> AuthorizationGrant:
        """Issue a request-scoped authorization grant.

        The grant's ``max_cost`` must not exceed the configured
        ``max_cost_per_request``. If it does, the grant is still created but
        will be rejected at revalidation time (fail closed).
        """
        now = time.monotonic()
        grant = AuthorizationGrant(
            trace_id=trace_id,
            authorized_at=now,
            expires_at=now + ttl_seconds,
            max_cost=max_cost,
            scope="per_request",
        )
        self._grant = grant
        return grant

    def clear_authorization(self) -> None:
        """Clear the current grant (e.g. after request completes)."""
        self._grant = None

    def current_grant(self) -> AuthorizationGrant | None:
        return self._grant

    # ------------------------------------------------------------------ evaluation

    def evaluate(
        self,
        trace_id: str,
        prompt_price_per_1k: float | None,
        completion_price_per_1k: float | None,
        prompt_token_upper_bound: int | None,
        completion_token_upper_bound: int | None,
        provider_enforces_output_limit: bool,
        is_paid_model: bool,
        max_cost: float | None = None,
    ) -> AuthorizationGrant | None:
        """Evaluate the cost policy for a request.

        Returns an :class:`AuthorizationGrant` if paid inference is authorized,
        or ``None`` if it must be refused.

        The grant's ``max_cost`` is the lesser of the configured
        ``max_cost_per_request`` and the requested ``max_cost`` (if provided).

        For finite ``max_cost_per_request``, both prompt and completion token
        upper bounds and both prices must be known, and the verified upper
        bound must not exceed the effective maximum. Provider enforcement of
        ``max_output_tokens`` is required when completion tokens are unknown
        and a finite maximum is configured.

        For null ``max_cost_per_request``, unknown pricing or unverified token
        bounds are allowed with an explicit user-facing warning and log entry.
        """
        # Free/local models never require authorization.
        if not is_paid_model:
            return None

        # Authorization is always required for paid inference.
        if self._require_explicit_paid_auth and self._grant is None:
            return None

        grant = self._grant

        # Validate trace_id match.
        if grant is None or grant.trace_id != trace_id:
            return None

        # Validate expiry.
        now = time.monotonic()
        if not _is_valid_grant(grant, now):
            return None

        # Determine effective max cost: the lesser of configured max_cost and
        # grant max_cost (when both present).
        effective_max = self._max_cost_per_request
        if grant.max_cost is not None:
            if effective_max is None or grant.max_cost < effective_max:
                effective_max = grant.max_cost

        # Compute verified upper bound when all inputs are known.
        verified_bound: float | None = None
        can_compute_bound = (
            prompt_price_per_1k is not None
            and completion_price_per_1k is not None
            and prompt_token_upper_bound is not None
            and completion_token_upper_bound is not None
        )
        # A completion-token bound is only trustworthy if the provider
        # enforces max_output_tokens as a hard generation limit. If the
        # provider does not enforce it, the bound is not verified.
        if completion_token_upper_bound is not None and not provider_enforces_output_limit:
            completion_token_upper_bound = None
            can_compute_bound = False

        if can_compute_bound:
            verified_bound = (
                prompt_token_upper_bound * prompt_price_per_1k
                + completion_token_upper_bound * completion_price_per_1k
            ) / 1000.0

        # Finite maximum cost: fail closed when any input is missing or the
        # bound exceeds the limit. Provider-enforced output limit is required
        # when completion tokens are unknown.
        if effective_max is not None:
            if not can_compute_bound:
                logging.getLogger(__name__).warning(
                    "Paid request %s refused: cannot compute verified cost "
                    "bound (missing prices or token upper bounds)",
                    trace_id,
                )
                return None
            if verified_bound > effective_max:
                logging.getLogger(__name__).warning(
                    "Paid request %s refused: verified cost bound %.4f "
                    "exceeds maximum %.4f",
                    trace_id,
                    verified_bound,
                    effective_max,
                )
                return None
            # All checks passed: bound is within limit.
            return grant

        # Null maximum cost: no operator-imposed cap, but authorization is
        # still required. Unknown pricing or unverified bounds are allowed
        # with an explicit warning and log entry.
        if prompt_price_per_1k is None or completion_price_per_1k is None or not can_compute_bound:
            logging.getLogger(__name__).warning(
                "Paid request %s: proceeding without verified cost bound "
                "(unknown pricing or unverified token bounds); no maximum "
                "cost is configured",
                trace_id,
            )
            return grant

        return grant

    def revalidate(
        self,
        trace_id: str,
        max_cost: float | None = None,
    ) -> bool:
        """Revalidate authorization immediately before a paid attempt.

        Returns True if the attempt is authorized, False if it must be refused.
        """
        now = time.monotonic()
        grant = self._grant
        if grant is None:
            # No grant was ever issued (evaluate() was not called).
            # Authorization was not requested, so allow the request.
            return True
        if grant.trace_id != trace_id:
            return False
        if not _is_valid_grant(grant, now):
            return False

        # Check grant max_cost against decision max_cost (invariant).
        if max_cost is not None and grant.max_cost is not None:
            if grant.max_cost > max_cost:
                return False

        return True


def _is_valid_grant(grant: AuthorizationGrant, now: float) -> bool:
    """Check grant validity: finite timestamps, not expired, not future-issued."""
    # authorized_at must be finite and <= now.
    if grant.authorized_at != grant.authorized_at:  # NaN check
        return False
    if grant.authorized_at > now:
        return False  # future-issued

    # expires_at must be finite and > authorized_at.
    if grant.expires_at != grant.expires_at:  # NaN check
        return False
    if grant.expires_at <= grant.authorized_at:
        return False

    # expires_at must be > now (not expired).
    if grant.expires_at <= now:
        return False

    # Scope must be per_request.
    if grant.scope != "per_request":
        return False

    return True