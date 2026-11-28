"""Selection manager — model selection scope and precedence.

Three scopes stored simultaneously:
  * Persistent — stored in ami_state.json, survives restart.
  * Session — memory only, until desktop session ends or restart.
  * Temporary — bound to one request/trace ID, auto-cleared.

Precedence (corrected):
  explicit request > temporary > session > persistent > automatic

Persistent never overrides temporary. Session and temporary selections are
never persisted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .model_registry import ModelProfile
from .provider_registry import ProviderProfile


@dataclass(frozen=True)
class SelectionEntry:
    provider_id: str
    model_id: str | None
    mode: str  # "exact_model" | "provider_only" | "automatic"
    set_at: datetime
    trace_id: str | None = None  # Set only for temporary selections


@dataclass(frozen=True)
class SelectionState:
    persistent: SelectionEntry | None = None    # stored in ami_state.json
    session: SelectionEntry | None = None       # memory only
    temporary: tuple[SelectionEntry, ...] = ()  # keyed by trace_id; auto-cleared


class SelectionManager:
    """Manages model selection scope and precedence with simultaneous scope
    storage and three distinct selection modes.
    """

    def __init__(
        self,
        provider_profiles: dict[str, ProviderProfile],
        model_profiles: dict[str, ModelProfile],
    ) -> None:
        self._provider_profiles = provider_profiles
        self._model_profiles = model_profiles
        self._state = SelectionState(
            persistent=None,
            session=None,
            temporary={},
        )
        # Local-only / cloud-only constraints (persisted in selection state)
        self._local_only: bool = False
        self._cloud_only: bool = False

    # ------------------------------------------------------------------ scope access

    def active_selection(self, trace_id: str) -> SelectionEntry | None:
        """Return the effective selection for the current request.

        Precedence: temporary (bound to trace_id) > session > persistent > None.
        """
        for entry in self._state.temporary:
            if entry.trace_id == trace_id:
                return entry
        if self._state.session is not None:
            return self._state.session
        if self._state.persistent is not None:
            return self._state.persistent
        return None

    def resolve_prefer(self, trace_id: str) -> str | None:
        """Return the RoutingRequest.prefer value for the current request.

        For exact_model selection returns "provider_id:model_id"; for
        provider_only returns just "provider_id"; for automatic returns None.
        """
        selection = self.active_selection(trace_id)
        if selection is None:
            return None
        if selection.mode == "exact_model" and selection.model_id:
            return f"{selection.provider_id}:{selection.model_id}"
        if selection.mode == "provider_only":
            return selection.provider_id
        return None

    def resolve_mode(self, trace_id: str) -> str:
        """Return the selection mode for the current request."""
        selection = self.active_selection(trace_id)
        if selection is None:
            return "automatic"
        return selection.mode

    def is_automatic(self, trace_id: str) -> bool:
        """Return True if automatic routing is active (no manual override)."""
        return self.resolve_mode(trace_id) == "automatic"

    def current_scope(self, trace_id: str) -> str:
        """Return the current selection scope for a trace ID.

        Returns one of: "temporary", "session", "persistent", "automatic".
        """
        for entry in self._state.temporary:
            if entry.trace_id == trace_id:
                return "temporary"
        if self._state.session is not None:
            return "session"
        if self._state.persistent is not None:
            return "persistent"
        return "automatic"

    # ------------------------------------------------------------------ scope mutation

    def set_temporary(
        self,
        trace_id: str,
        provider_id: str,
        model_id: str | None,
        mode: str,
    ) -> None:
        """Set a temporary selection bound to one request/trace ID.

        Auto-cleared after the request completes or fails.
        """
        temp = list(self._state.temporary)
        # Remove any existing entry for this trace_id
        temp = [e for e in temp if e.trace_id != trace_id]
        temp.append(
            SelectionEntry(
                provider_id=provider_id,
                model_id=model_id,
                mode=mode,
                set_at=datetime.now(),
                trace_id=trace_id,
            )
        )
        self._state = SelectionState(
            persistent=self._state.persistent,
            session=self._state.session,
            temporary=tuple(temp),
        )

    def set_session(
        self, provider_id: str, model_id: str | None, mode: str
    ) -> None:
        """Set a session-level selection (memory only)."""
        self._state = SelectionState(
            persistent=self._state.persistent,
            session=SelectionEntry(
                provider_id=provider_id,
                model_id=model_id,
                mode=mode,
                set_at=datetime.now(),
            ),
            temporary=self._state.temporary,
        )

    def set_persistent(
        self, provider_id: str, model_id: str | None, mode: str
    ) -> None:
        """Set a persistent selection (stored in ami_state.json, survives restart)."""
        self._state = SelectionState(
            persistent=SelectionEntry(
                provider_id=provider_id,
                model_id=model_id,
                mode=mode,
                set_at=datetime.now(),
            ),
            session=self._state.session,
            temporary=self._state.temporary,
        )

    def clear_temporary(self, trace_id: str) -> None:
        """Remove only the temporary selection for that trace ID."""
        temp = tuple(e for e in self._state.temporary if e.trace_id != trace_id)
        self._state = SelectionState(
            persistent=self._state.persistent,
            session=self._state.session,
            temporary=temp,
        )

    def clear_session(self) -> None:
        """Remove the session selection (does not affect persistent)."""
        self._state = SelectionState(
            persistent=self._state.persistent,
            session=None,
            temporary=self._state.temporary,
        )

    def clear_persistent(self) -> None:
        """Remove the persistent default from ami_state.json.

        Only via explicit user action.
        """
        self._state = SelectionState(
            persistent=None,
            session=self._state.session,
            temporary=self._state.temporary,
        )

    def return_to_automatic(self, trace_id: str) -> None:
        """Return the current request to automatic routing without deleting
        persistent preferences. Clears temporary for that trace ID only.
        """
        self.clear_temporary(trace_id)

    # ------------------------------------------------------------------ constraints

    def get_local_only(self) -> bool:
        return self._local_only

    def get_cloud_only(self) -> bool:
        return self._cloud_only

    def set_local_only(self, value: bool) -> None:
        self._local_only = value

    def set_cloud_only(self, value: bool) -> None:
        self._cloud_only = value

    # ------------------------------------------------------------------ state snapshot

    def snapshot(self) -> SelectionState:
        """Return a shallow copy of the current selection state."""
        return SelectionState(
            persistent=self._state.persistent,
            session=self._state.session,
            temporary=self._state.temporary,
        )

    def load_from_snapshot(self, state: SelectionState) -> None:
        """Replace selection state from a snapshot (e.g. after loading
        ami_state.json)."""
        self._state = state
