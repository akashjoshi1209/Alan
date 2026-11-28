"""AMI persistent state — ``config/ami_state.json``.

Supplementary-only state that never duplicates provider definitions, endpoints,
priorities, or credential values. Gitignored; versioned; validated on load;
safe to rebuild if corrupted.

Contains:
  * capability_overrides — operator-declared model capabilities
  * locality_overrides — operator-declared model locality
  * performance — measured benchmark observations (not guarantees)
  * health — provider health check results
  * selection — persistent user default only (session/temporary are memory-only)
  * cost_policy — persistent cost policy (max_cost_per_request, etc.)

Authorization grants (``AuthorizationGrant``) are runtime-only, trace-ID-bound
request state and are never written here.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import CONFIG_DIR
from .capability_manager import validate_capability_overrides

STATE_FILE = CONFIG_DIR / "ami_state.json"
CURRENT_VERSION = 6


@dataclass
class AmiState:
    """In-memory representation of the AMI state file."""

    version: int = CURRENT_VERSION
    capability_overrides: dict[str, dict] = field(default_factory=dict)
    locality_overrides: dict[str, str] = field(default_factory=dict)
    performance: dict[str, dict] = field(default_factory=dict)
    health: dict[str, dict] = field(default_factory=dict)
    selection: dict[str, Any] = field(default_factory=dict)
    cost_policy: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "capability_overrides": validate_capability_overrides(
                self.capability_overrides
            ),
            "locality_overrides": self.locality_overrides,
            "performance": self.performance,
            "health": self.health,
            "selection": self.selection,
            "cost_policy": self.cost_policy,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AmiState":
        # Invalid tri-state values are rejected: a corrupt override must never
        # be coerced into SUPPORTED by a later consumer.
        overrides = validate_capability_overrides(
            data.get("capability_overrides", {})
        )
        return cls(
            version=int(data.get("version", CURRENT_VERSION)),
            capability_overrides=overrides,
            locality_overrides=data.get("locality_overrides", {}),
            performance=data.get("performance", {}),
            health=data.get("health", {}),
            selection=data.get("selection", {}),
            cost_policy=data.get("cost_policy", {}),
        )


def load() -> AmiState:
    """Load ``ami_state.json`` from disk.

    Returns a valid (possibly empty) state if the file is missing, malformed,
    or has an incompatible version. Never raises.
    """
    if not STATE_FILE.is_file():
        return AmiState()
    try:
        text = STATE_FILE.read_text(encoding="utf-8")
        data = json.loads(text)
        if not isinstance(data, dict):
            return AmiState()
        return AmiState.from_dict(data)
    except (json.JSONDecodeError, OSError, ValueError):
        # Corrupt or unreadable: return empty state. Caller may rebuild.
        return AmiState()


def save(state: AmiState) -> None:
    """Atomically write ``ami_state.json`` to disk.

    Uses a temporary file + rename so a crash never leaves a half-written
    state file. Creates parent directories if needed.
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(
            json.dumps(state.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(STATE_FILE)
    except OSError:
        # Best-effort persistence: a failed save must not bring down Alan.
        try:
            tmp.unlink(missing_ok=True)  # type: ignore[attr-defined]
        except OSError:
            pass


def default_cost_policy() -> dict[str, Any]:
    """Default cost policy: no max cost, explicit paid auth required,
    per-request scope only."""
    return {
        "max_cost_per_request": None,
        "require_explicit_paid_auth": True,
        "default_auth_scope": "per_request",
    }


def default_selection() -> dict[str, Any]:
    """Default selection state: no persistent default, empty session/temporary."""
    return {
        "persistent": None,
        "session": None,
        "temporary": {},
    }


def empty_state() -> AmiState:
    """Return a fresh, empty AMI state with defaults."""
    return AmiState(
        version=CURRENT_VERSION,
        capability_overrides={},
        locality_overrides={},
        performance={},
        health={},
        selection=default_selection(),
        cost_policy=default_cost_policy(),
    )
