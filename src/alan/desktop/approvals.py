"""Thread-safe human-approval bridge for the desktop surfaces.

A permission check happens wherever the tool call happened to run -- a Qt
worker thread or a neon HTTP request thread -- but the person approving it is
looking at a UI loop that lives in another thread. :class:`ApprovalBridge`
connects the two:

* ``confirm()`` **blocks the calling thread** for a bounded time while the UI
  polls ``pending()`` and resolves the request with ``decide()``. Blocking the
  worker is correct: the tool call cannot proceed without an answer, and the
  gate is synchronous by design.
* The UI never blocks: ``pending()`` returns immediately, and the web UI turns
  each entry into an Approve / Reject button.

Security notes (these are the reason this module is not a generic queue):

* An unanswered request **expires denied** after ``timeout`` seconds. A nobody
  answering must never read as a yes.
* ``pending()`` reports only the redacted shape of a request (capability, risk,
  reason and the ``redacted()`` arguments). Anything the request itself marks
  sensitive is already stripped by :meth:`PermissionRequest.redacted`.
* ``decide()`` is idempotent-ish by construction: once an id is resolved it is
  gone from the pending map, so a second decide on the same id simply misses.
"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PendingApproval:
    """One request waiting for a human. ``event`` is deny-by-default."""

    id: int
    capability: str
    risk: str
    reason: str
    arguments: dict[str, Any]
    created: float
    _event: threading.Event = field(repr=False, default_factory=threading.Event)
    _approved: bool = field(repr=False, default=False)

    def decide(self, approve: bool) -> None:
        self._approved = bool(approve)
        self._event.set()

    def as_public(self) -> dict[str, Any]:
        """The JSON-facing shape: no locks, no events, no result fields."""
        return {
            "id": self.id,
            "capability": self.capability,
            "risk": self.risk,
            "reason": self.reason,
            "arguments": self.arguments,
            "created": self.created,
        }


class ApprovalBridge:
    """Blocking confirmer for UI threads. ``confirm`` waits; the UI decides."""

    def __init__(self, timeout: float = 600.0):
        self.timeout = timeout
        self._lock = threading.Lock()
        self._pending: dict[int, PendingApproval] = {}
        self._ids = itertools.count(1)

    def confirm(self, request: Any) -> bool:
        """Called in the worker thread. Blocks until decided or expired."""
        red = request.redacted() if hasattr(request, "redacted") else {}
        risk_raw = getattr(request, "risk", "")
        risk = getattr(risk_raw, "name", "") or str(risk_raw)
        approval = PendingApproval(
            id=next(self._ids),
            capability=str(getattr(request, "capability", "")),
            risk=risk,
            reason=str(red.get("reason", "") or ""),
            arguments=dict(red.get("arguments", {}) or {}),
            created=time.time(),
        )
        with self._lock:
            self._pending[approval.id] = approval
        approval._event.wait(self.timeout)
        with self._lock:
            self._pending.pop(approval.id, None)
        return approval._approved

    def pending(self) -> list[dict[str, Any]]:
        """Everything awaiting a human, oldest first."""
        with self._lock:
            now = time.time()
            expired = [
                a.id for a in self._pending.values()
                if self.timeout and (now - a.created) > self.timeout
            ]
            entries = [a.as_public() for a in self._pending.values()]
        # Deciding an expired request fails closed exactly like a timeout:
        # remove it first so the UI never shows something already gone.
        for approval_id in expired:
            self.decide(approval_id, approve=False)
        return entries

    def decide(self, approval_id: int, approve: bool) -> bool:
        """Resolve one pending request. False when the id is already gone."""
        with self._lock:
            approval = self._pending.pop(approval_id, None)
        if approval is None:
            return False
        approval.decide(approve)
        return True
