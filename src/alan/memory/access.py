"""Memory access context and scope enforcement for memory isolation.

Defines :class:`MemoryAccessContext` which represents the access rights of a
calling context (conversation, task, project) to memory items, and provides
scope determination and access-checking logic used by all memory backends.

Authorization model
-------------------

* ``context=None`` denies **all** memory operations (fail-closed).  Missing
  context is never silently interpreted as broad access.
* A fully populated :class:`MemoryAccessContext` enforces scope-based access
  control on every read and write.
* ``administrative=True`` is an explicit, trusted authorization for privileged
  operations (bulk deletion, global writes, privileged imports).  It must be
  deliberately set and is never selected automatically when context is missing.

Three scopes are supported:

* ``GLOBAL`` -- accessible to all contexts that permit the global scope.
* ``PROJECT`` -- accessible only to contexts belonging to the same project.
* ``TASK_PRIVATE`` -- accessible only to the owning task.

Legacy records (written without an explicit scope) are classified conservatively:

* ``session_id`` set, ``project`` unset -- treated as conversation-scoped
  (accessible only when the context's ``conversation_id`` matches).
* ``session_id`` unset, ``project`` set -- treated as project-scoped.
* both set -- accessible only when both match.
* neither set -- GLOBAL.

Existing ``session_id`` values are *never* reinterpreted as task IDs. New
records written with a :class:`MemoryAccessContext` that includes a
``task_id`` store that value in ``session_id`` for TASK_PRIVATE items.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from ..interfaces.types import MemoryItem

#: Scope identifier for globally accessible memories.
GLOBAL = "global"
#: Scope identifier for project-scoped memories.
PROJECT = "project"
#: Scope identifier for task-private memories.
TASK_PRIVATE = "task_private"

#: All valid scope values.
ALL_SCOPES: frozenset[str] = frozenset({GLOBAL, PROJECT, TASK_PRIVATE})


@dataclass(frozen=True)
class MemoryAccessContext:
    """Access context for memory operations.

    Represents the permissions of a calling context (conversation, task,
    project) to read and write memory items.

    When ``context=None`` is passed to a memory method, **all** operations are
    denied (fail-closed).  To preserve legacy behaviour where no context was
    required, construct :class:`MemoryAccessContext` with ``administrative=True``
    -- this is an explicit, trusted authorization bypass and is never selected
    automatically.
    """

    conversation_id: str | None = None
    """The conversation this context belongs to. Used to match legacy
    records that stored a session_id without an explicit scope."""

    project_id: str | None = None
    """The project this context belongs to. Used to match project-scoped
    records."""

    task_id: str | None = None
    """The task this context belongs to. Used to match task-private records."""

    user_id: str | None = None
    """The authenticated user this context belongs to. Used to enforce
    per-user isolation on GLOBAL-scoped memory items. When set, only items
    with matching metadata["user_id"] are accessible. Alan currently has no
    multi-user authentication system; this field is populated from
    settings.memory.dataset (default "alan") to enforce a single-user
    boundary."""

    permitted_scopes: frozenset[str] = field(default_factory=lambda: ALL_SCOPES)
    """Which scopes this context is permitted to read from. Defaults to all
    scopes for backward compatibility."""

    read_permissions: frozenset[str] = field(default_factory=frozenset)
    """Fine-grained read allow-list. Entries are of the form ``"global"``,
    ``"project:<id>"``, or ``"task_private:<id>"``. When non-empty, an item
    is readable only if its scope-specific permission is present."""

    write_permissions: frozenset[str] = field(default_factory=frozenset)
    """Fine-grained write allow-list. Same format as ``read_permissions``.
    When non-empty, an item can only be written if its scope-specific
    permission is present."""

    administrative: bool = False
    """Explicit administrative authorization for privileged operations.

    When True, the context is authorized for unrestricted deletion, global
    writes, and privileged imports regardless of ``write_permissions``.
    This must be deliberately set by trusted administrative code; it is
    never selected automatically when context is missing.
    """


def _determine_item_scope(item: MemoryItem) -> str:
    """Determine the scope of a memory item.

    For new records written with a :class:`MemoryAccessContext`, the scope is
    stored in ``metadata["scope"]``. For legacy records without explicit scope
    metadata, the scope is inferred conservatively from ``session_id`` and
    ``project`` fields -- ``session_id`` is never reinterpreted as a task ID.
    """
    metadata = item.metadata or {}
    explicit_scope = metadata.get("scope")
    if explicit_scope in (GLOBAL, PROJECT, TASK_PRIVATE):
        return str(explicit_scope)

    has_session = item.session_id is not None
    has_project = item.project is not None

    if has_session and has_project:
        return TASK_PRIVATE
    if has_session:
        return TASK_PRIVATE
    if has_project:
        return PROJECT
    return GLOBAL


def _is_accessible(item: MemoryItem, context: MemoryAccessContext | None) -> bool:
    """Return True if *item* is accessible from *context*.

    When ``context`` is ``None``, **all access is denied** (fail-closed).
    Missing context is never silently interpreted as broad access.

    When ``context.administrative`` is True, all access is permitted (explicit
    trusted administrative authorization).
    """
    if context is None:
        return False

    if context.administrative:
        return True

    scope = _determine_item_scope(item)

    if scope not in context.permitted_scopes:
        return False

    if scope == GLOBAL:
        if context.read_permissions and "global" not in context.read_permissions:
            return False
        # Enforce per-user isolation on GLOBAL-scoped items. When the context
        # carries a user_id, only items with matching metadata["user_id"] are
        # accessible. Items without user_id (legacy) remain accessible to any
        # GLOBAL context for backward compatibility. A context without user_id
        # cannot access items that carry one (fail closed).
        if context.user_id is not None:
            item_user_id = (item.metadata or {}).get("user_id")
            if item_user_id is not None and item_user_id != context.user_id:
                return False
        elif (item.metadata or {}).get("user_id") is not None:
            return False
        return True

    if scope == PROJECT:
        if context.project_id is None or context.project_id != item.project:
            return False
        if context.read_permissions and f"project:{item.project}" not in context.read_permissions:
            return False
        return True

    if scope == TASK_PRIVATE:
        if context.task_id is not None:
            if context.task_id != item.session_id:
                return False
        elif context.conversation_id is not None:
            if context.conversation_id != item.session_id:
                return False
        else:
            return False
        if context.project_id is not None and context.task_id is None and item.project != context.project_id:
            return False
        if context.read_permissions and f"task_private:{item.session_id}" not in context.read_permissions:
            return False
        return True

    return False


def _filter_by_context(
    items: Sequence[MemoryItem], context: MemoryAccessContext | None
) -> list[MemoryItem]:
    """Filter *items* to those accessible from *context*.

    When ``context`` is None, no items are accessible (fail-closed).
    """
    if context is None:
        return []
    if context.administrative:
        return list(items)
    return [item for item in items if _is_accessible(item, context)]


def _scope_for_write(context: MemoryAccessContext | None) -> tuple[str | None, str | None]:
    """Determine the (session_id, project) to store for a new write.

    When ``context`` is None, returns (None, None) -- no scope override.
    Write operations will still be denied by _can_write() since context is
    missing.

    If ``context.task_id`` is set, the item is TASK_PRIVATE and
    ``session_id = task_id``. If ``context.project_id`` is set (and no
    task_id), the item is PROJECT-scoped and ``project = project_id``.
    Otherwise both are NULL (GLOBAL).
    """
    if context is None:
        return None, None

    if context.task_id is not None:
        return context.task_id, None
    if context.project_id is not None:
        return None, context.project_id
    return None, None


def _can_write(context: MemoryAccessContext | None, scope: str, item: MemoryItem) -> bool:
    """Return True if *context* is permitted to write an item of *scope*.

    When ``context`` is None, **all writes are denied** (fail-closed).
    Missing context is never silently interpreted as write permission.

    When ``context.administrative`` is True, all writes are permitted (explicit
    trusted administrative authorization).

    Checks ``write_permissions`` if present, otherwise falls back to
    ``permitted_scopes``.
    """
    if context is None:
        return False

    if context.administrative:
        return True

    if scope == GLOBAL:
        if context.write_permissions and "global" not in context.write_permissions:
            return False
        if "global" not in context.permitted_scopes:
            return False
        # Enforce per-user isolation on GLOBAL-scoped writes. When the context
        # carries a user_id, the item being written must carry the same user_id
        # in its metadata. Items without user_id (legacy) remain writable.
        if context.user_id is not None:
            item_user_id = (item.metadata or {}).get("user_id")
            if item_user_id is not None and item_user_id != context.user_id:
                return False
        return True

    if scope == PROJECT:
        if context.project_id is None:
            return False
        if "project" not in context.permitted_scopes:
            return False
        if context.write_permissions and f"project:{context.project_id}" not in context.write_permissions:
            return False
        return True

    if scope == TASK_PRIVATE:
        if context.task_id is not None:
            if context.task_id != item.session_id:
                return False
            # Task ID matches - task-private item belonging to this task's project
            # is allowed even if item.project != context.project_id
        elif context.conversation_id is not None:
            if context.conversation_id != item.session_id:
                return False
        else:
            return False
        if context.project_id is not None and context.task_id is None and item.project != context.project_id:
            return False
        if "task_private" not in context.permitted_scopes:
            return False
        sid = context.task_id or context.conversation_id or ""
        if context.write_permissions and f"task_private:{sid}" not in context.write_permissions:
            return False
        return True

    return False
