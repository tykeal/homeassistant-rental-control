# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Bind a reservation's owner to its planned slot, falling back on proof.

An eligible guest must always get a door code. The verified write path
first relocates the ledger owner to the planned slot. When that refuses
only because of ledger bookkeeping (see ``FALLBACK_REASONS``), a fresh
read of the verified lock decides: if it proves the planned slot empty,
the code absent from every readable managed slot with none unreadable,
and no fence pending for the slot, the stale sighting flags are cleared
and the owner's stale fences resolved in one protected snapshot, and
the relocation decides again on the corrected ledger. Nothing is written
to the lock here, and every refusal about the lock itself still holds.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from datetime import datetime
import logging
import secrets
from typing import Any

from .allocator.models import ProtectionLoadResult
from .allocator.models import ProtectionLoadState
from .allocator.registry import AllocationRegistry
from .keymaster_operation_fences import _current_exclusion_snapshot
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_operation_validation import _authorization_inputs
from .keymaster_owner_fallback_evidence import FALLBACK_REASONS
from .keymaster_owner_fallback_evidence import StaleBookkeeping
from .keymaster_owner_fallback_evidence import evaluate_stale_bookkeeping
from .keymaster_owner_relocation import async_relocate_owner_for_planned_set
from .keymaster_owner_relocation_evidence import RelocationRequest

_LOGGER = logging.getLogger(__name__)


async def async_bind_owner_for_planned_set(
    coordinator: Any, slot: int, identity_key: str, properties: tuple[str, ...]
) -> str | None:
    """Relocate the owner for a planned SET, reconciling stale bookkeeping."""
    reason = await async_relocate_owner_for_planned_set(
        coordinator, slot, identity_key, properties
    )
    if reason not in FALLBACK_REASONS:
        return reason
    try:
        refusal = await _async_reconcile_stale_bookkeeping(
            coordinator, slot, identity_key
        )
    except Exception:
        _LOGGER.debug("Stale bookkeeping reconciliation failed", exc_info=True)
        return reason
    if refusal is not None:
        return refusal or reason
    retry = await async_relocate_owner_for_planned_set(
        coordinator, slot, identity_key, properties
    )
    if retry is None:
        _LOGGER.info(
            "Rental Control entry %s corrected stale door code records (%s) "
            "after fresh lock reads proved slot %d empty and the code absent",
            _entry_id(coordinator),
            reason,
            slot,
        )
    return retry


async def _async_reconcile_stale_bookkeeping(
    coordinator: Any, slot: int, identity_key: str
) -> str | None:
    """Commit the stale facts' correction, or name why it cannot.

    An empty string means there was nothing stale to correct, so the
    relocation's own refusal stands.
    """
    from .allocator.singleton import get_allocator

    rc_entry_id = _entry_id(coordinator)
    hass = coordinator.hass
    inputs = _authorization_inputs(hass, rc_entry_id)
    allocator = get_allocator(hass)
    if (
        inputs is None
        or allocator is None
        or not inputs.store.uses_async_lock(allocator._lock)
    ):
        return "intent_unavailable"
    request = RelocationRequest(coordinator, rc_entry_id, slot, identity_key)
    plan = evaluate_stale_bookkeeping(request, inputs, allocator)
    if plan is None:
        return ""
    if isinstance(plan, str):
        return plan
    result = await async_commit_stale_bookkeeping(
        hass,
        plan,
        inputs,
        allocator,
        lambda current: evaluate_stale_bookkeeping(request, current, allocator),
    )
    if result.state is not ProtectionLoadState.VALID_V2:
        _LOGGER.debug(
            "Stale bookkeeping correction refused for slot %d: %s",
            slot,
            result.failure_code,
        )
        return "relocation_commit_refused"
    return None


async def async_commit_stale_bookkeeping(
    hass: Any,
    plan: StaleBookkeeping,
    inputs: _AuthorizationInputs,
    allocator: Any,
    reevaluate: Callable[[_AuthorizationInputs], object],
) -> ProtectionLoadResult:
    """Clear stale sightings and resolve stale fences in one snapshot.

    ``reevaluate`` re-derives the plan from current inputs right before
    protected I/O; any difference refuses the commit.
    """
    from .allocator.registry_mutation import observation_preflight
    from .allocator.registry_safety_models import resolve_fence_to_tombstone
    from .allocator.registry_snapshot import SnapshotCommitHooks
    from .allocator.registry_snapshot import async_commit_registry_snapshot
    from .allocator.registry_snapshot import serialize_exclusion_snapshots

    def mutate(candidate: AllocationRegistry) -> None:
        """Record exactly the evaluated owners as no longer seen."""
        for identity_key in plan.unseen_owners:
            record = candidate.record_for_identity(identity_key)
            owners = [
                owner
                for owner in getattr(record, "owners", ())
                if owner.identity_key == identity_key
            ]
            if len(owners) != 1 or not owners[0].lock_observed:
                raise ValueError("owner_changed")
            owners[0].lock_observed = False

    def safety_transition(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Resolve each stale fence the fresh read proved empty."""
        fences, tombstones = data.get("pending_fences"), data.get("tombstones")
        if not isinstance(fences, list) or not isinstance(tombstones, list):
            raise ValueError("invalid_safety_history")
        for fence_id in plan.stale_fences:
            matches = [fence for fence in fences if fence.get("fence_id") == fence_id]
            if len(matches) != 1:
                raise ValueError("fence_changed")
            fences.remove(matches[0])
            tombstones.append(
                resolve_fence_to_tombstone(
                    matches[0],
                    tombstone_id=secrets.token_hex(16),
                    resolved_transaction_id=transaction_id,
                    resolved_generation=generation,
                    resolution_kind="clear_confirmed",
                    retained_at=datetime.now(UTC).isoformat(),
                )
            )

    def event_loop_preflight() -> ProtectionLoadResult | None:
        """Re-read every piece of evidence before protected I/O."""
        current = _authorization_inputs(hass, plan.rc_entry_id)
        if (
            current is None
            or current.lifecycle is not inputs.lifecycle
            or current.lifecycle.generation != inputs.lifecycle.generation
            or current.token != inputs.token
            or current.association != inputs.association
            or observation_preflight(allocator, [plan.observation]) is not None
            or reevaluate(current) != plan
        ):
            return ProtectionLoadResult(
                ProtectionLoadState.UNAVAILABLE,
                failure_code="operation_not_current",
            )
        return None

    _generation, exclusions = _current_exclusion_snapshot(
        hass, serialize_exclusion_snapshots
    )
    return await async_commit_registry_snapshot(
        allocator,
        inputs.store,
        mutate,
        exclusions,
        lambda: _current_exclusion_snapshot(hass, serialize_exclusion_snapshots),
        hooks=SnapshotCommitHooks(
            safety_transition=safety_transition,
            event_loop_preflight=event_loop_preflight,
        ),
    )


def _entry_id(coordinator: Any) -> str:
    """Return the coordinator's config entry ID."""
    entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    return entry_id if isinstance(entry_id, str) else ""
