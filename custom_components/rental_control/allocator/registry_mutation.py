# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Stage allocator mutations and publish only acknowledged snapshots."""

from __future__ import annotations

from collections.abc import Callable
import copy
import hashlib
import json
import logging
from typing import Any
from typing import TypeVar
from typing import cast

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..keymaster_lifecycle_registry import get_keymaster_lifecycle
from .adoption_barriers import ADOPTION_BARRIERS
from .adoption_barriers import serialize_adoption_barriers
from .allocator_protocol import AllocatorState
from .barrier_repairs import sync_barrier_repairs
from .models import CycleObservation
from .models import ProtectionLoadResult
from .models import ProtectionLoadState
from .owner_transitions import owner_transition_authorizer
from .registry import AllocationRegistry
from .registry_snapshot import SnapshotCommitHooks
from .registry_snapshot import async_commit_registry_snapshot
from .registry_snapshot import serialize_exclusion_snapshots
from .store import serialize_registry_ledger

_PROJECTED_FIELDS = (
    "_registry_lost",
    "_registry_missing",
    "_pending_adoption",
    "_adopted_locks",
    "_read_pending_locks",
    "_pending_adoption_slots",
    "_readoption_barriers",
    "_gate_deadline",
    "_gate_warning_sent",
    "_reported_identity_mismatches",
    "_conflict_verdicts",
    "_observed_locks",
    "_lock_holds",
)
_LOGGER = logging.getLogger(__name__)
_AllocatorT = TypeVar("_AllocatorT", bound=AllocatorState)


def clone_allocator(allocator: _AllocatorT) -> _AllocatorT:
    """Clone mutable allocator state for one lock-protected calculation."""
    staged: Any = copy.copy(allocator)
    staged._registry = copy.deepcopy(allocator._registry)
    for field in _PROJECTED_FIELDS:
        setattr(staged, field, copy.deepcopy(getattr(allocator, field)))
    staged._after_commit_actions = []
    return cast(_AllocatorT, staged)


def after_commit(allocator: AllocatorState, action: Callable[[], None]) -> None:
    """Run a user-visible side effect only after its staged state is durable."""
    actions = getattr(allocator, "_after_commit_actions", None)
    if isinstance(actions, list):
        actions.append(action)
    else:
        action()


def log_after_commit(
    allocator: AllocatorState, logger: logging.Logger, message: str, *args: Any
) -> None:
    """Log an INFO message only once its staged state is durable."""
    after_commit(allocator, lambda: logger.info(message, *args))


def _publish_after_commit_actions(allocator: AllocatorState) -> None:
    """Publish queued notices after an acknowledged registry transaction."""
    actions = getattr(allocator, "_after_commit_actions", None)
    if not isinstance(actions, list):
        return
    for action in actions:
        try:
            action()
        except Exception:
            _LOGGER.warning("Deferred post-commit notice failed to publish")
    actions.clear()


def registry_changed(before: AllocationRegistry, after: AllocationRegistry) -> bool:
    """Compare persisted ledger fields without their refreshed timestamp."""
    first = serialize_registry_ledger(before)
    second = serialize_registry_ledger(after)
    first.pop("updated_at", None)
    second.pop("updated_at", None)
    return first != second


async def _commit_unchanged_registry(
    allocator: AllocatorState,
    baseline: AllocationRegistry,
    staged: AllocatorState,
    store: Any,
    event_loop_preflight: Callable[[], ProtectionLoadResult | None] | None,
) -> ProtectionLoadResult:
    """Revalidate before publishing staged state with an unchanged ledger."""
    async with allocator._lock:
        if allocator._registry != baseline:
            return ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="registry_changed",
            )
        if event_loop_preflight is not None:
            try:
                preflight_result = event_loop_preflight()
            except Exception:
                return ProtectionLoadResult(
                    ProtectionLoadState.UNAVAILABLE,
                    failure_code="snapshot_precondition_failed",
                )
            if preflight_result is not None:
                return preflight_result
        loaded = getattr(store, "loaded_result", None)
        result = (
            loaded
            if isinstance(loaded, ProtectionLoadResult)
            else ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="snapshot_unavailable",
            )
        )
        if result.state is not ProtectionLoadState.VALID_V2:
            return result
        readiness = getattr(store, "operation_snapshot_ready", None)
        try:
            ready = callable(readiness) and readiness()
        except Exception:
            ready = False
        if not ready:
            return ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="snapshot_unavailable",
            )
        _publish_staged_state(allocator, staged)
    _publish_after_commit_actions(staged)
    return result


def observation_preflight(
    allocator: AllocatorState,
    observations: list[CycleObservation],
) -> ProtectionLoadResult | None:
    """Reject locked observations that lost their selected lifecycle epoch.

    A verified entry's records are keyed by its Keymaster entry ID, so an
    observation keyed by anything else (a lock name) is never current.
    """
    from ..coordinator_helpers.cycle_requests import verified_observation_identity

    for observation in observations:
        if observation.lockname is None:
            continue
        current = verified_observation_identity(allocator.hass, observation.entry_id)
        if (
            current is None
            or observation.lockname != current[0]
            or observation.keymaster_entry_id != current[0]
            or observation.keymaster_generation != current[1]
        ):
            return ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="observation_not_current",
            )
        lifecycle = get_keymaster_lifecycle(allocator.hass, observation.entry_id)
        if lifecycle is None or not lifecycle.current:
            return ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="observation_not_current",
            )
    return None


def lockless_preflight(
    allocator: AllocatorState, entry_id: str
) -> ProtectionLoadResult | None:
    """Reject a lockless request when its entry is not authorized as lockless."""
    from ..keymaster_runtime import lockless_allocation_allowed

    entry = allocator.hass.config_entries.async_get_entry(entry_id)
    if entry is not None and not lockless_allocation_allowed(allocator.hass, entry):
        return ProtectionLoadResult(
            ProtectionLoadState.UNAVAILABLE,
            failure_code="operation_not_current",
        )
    return None


async def async_commit_staged_registry(
    allocator: AllocatorState,
    baseline: AllocationRegistry,
    staged: AllocatorState,
    *,
    authorize_owner_transition: (
        Callable[[AllocationRegistry, AllocationRegistry], bool] | None
    ) = None,
    safety_transition: (
        Callable[[AllocationRegistry, dict[str, Any], str, int], None] | None
    ) = None,
    event_loop_preflight: Callable[[], ProtectionLoadResult | None] | None = None,
    operation_lock_held: bool = False,
) -> ProtectionLoadResult:
    """Persist one staged ledger and publish its coupled in-memory state."""
    mutation_lock = getattr(allocator, "_mutation_lock", None)
    if mutation_lock is not None and not operation_lock_held:
        async with mutation_lock:
            return await async_commit_staged_registry(
                allocator,
                baseline,
                staged,
                authorize_owner_transition=authorize_owner_transition,
                safety_transition=safety_transition,
                event_loop_preflight=event_loop_preflight,
                operation_lock_held=True,
            )

    domain_data = allocator.hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    if store is None:
        return ProtectionLoadResult(
            ProtectionLoadState.UNAVAILABLE,
            failure_code="protected_store_missing",
        )

    barriers = dict(staged._readoption_barriers)
    if (
        not registry_changed(baseline, staged._registry)
        and barriers == allocator._readoption_barriers
    ):
        return await _commit_unchanged_registry(
            allocator, baseline, staged, store, event_loop_preflight
        )

    exclusion_generation, exclusions = _current_exclusion_snapshot(allocator.hass)
    committed_registry: AllocationRegistry | None = None
    state_published = False

    def replace_staged_registry(candidate: AllocationRegistry) -> None:
        """Replace only the exact registry from which this operation staged."""
        nonlocal committed_registry
        if candidate != baseline:
            raise ValueError("registry_changed")
        candidate.records = copy.deepcopy(staged._registry.records)
        candidate.code_ref_salt = staged._registry.code_ref_salt
        candidate.announced_conflicts = copy.deepcopy(
            staged._registry.announced_conflicts
        )
        candidate.by_identity = copy.deepcopy(staged._registry.by_identity)
        committed_registry = candidate

    def persist_safety(
        candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Persist staged adoption barriers and any coupled safety evidence."""
        data[ADOPTION_BARRIERS] = serialize_adoption_barriers(barriers)
        if safety_transition is not None:
            safety_transition(candidate, data, transaction_id, generation)

    def publish_state() -> None:
        """Project non-ledger state under the protected commit locks."""
        nonlocal state_published
        if committed_registry is None:
            raise ValueError("snapshot_projection_missing")
        staged._registry = committed_registry
        _publish_staged_state(allocator, staged)
        state_published = True

    try:
        return await async_commit_registry_snapshot(
            allocator,
            store,
            replace_staged_registry,
            exclusions,
            lambda: _current_exclusion_snapshot(allocator.hass),
            hooks=SnapshotCommitHooks(
                authorize_owner_transition=authorize_owner_transition,
                safety_transition=persist_safety,
                event_loop_preflight=event_loop_preflight,
                publish_state=publish_state,
            ),
            operation_lock_held=True,
        )
    finally:
        # Submitted I/O drains and projects acknowledged state even on cancellation.
        if state_published:
            _publish_after_commit_actions(staged)


def _publish_staged_state(allocator: AllocatorState, staged: AllocatorState) -> None:
    """Copy the staged registry and allocator gates into the live instance."""
    barriers_changed = allocator._readoption_barriers != staged._readoption_barriers
    allocator._registry = staged._registry
    for field in _PROJECTED_FIELDS:
        setattr(allocator, field, copy.deepcopy(getattr(staged, field)))
    if barriers_changed:
        sync_barrier_repairs(allocator)


def _current_exclusion_snapshot(hass: Any) -> tuple[int, list[dict[str, Any]]]:
    """Capture all current entry exclusions with a stable content generation."""
    exclusions = serialize_exclusion_snapshots(
        hass.config_entries.async_entries(DOMAIN)
    )
    encoded = json.dumps(
        exclusions,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    generation = int.from_bytes(hashlib.sha256(encoded).digest()[:8], "big")
    return generation, exclusions


__all__ = [
    "async_commit_staged_registry",
    "after_commit",
    "log_after_commit",
    "clone_allocator",
    "observation_preflight",
    "owner_transition_authorizer",
    "registry_changed",
]
