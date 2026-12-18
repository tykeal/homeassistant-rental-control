# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Durably move a ledger owner to its planned slot before a verified write.

The move is one protected snapshot: the staged ledger places the owner at
the planned slot, the snapshot appends the new slot's allocation fence
through the same path a write acknowledgement uses, and any allocation
fence at the old slot is resolved as released. The allocator release
guard must authorize the transition from a fresh observation (bound to
the verified lifecycle for an owner that never held a fence), and the
whole evidence is re-read before any file I/O. Nothing is written to the
lock here; a refused or failed commit leaves the ledger untouched.
"""

from __future__ import annotations

import logging
from typing import Any

from .allocator.association_references import ledger_allocation_references
from .allocator.models import ProtectionLoadResult
from .allocator.models import ProtectionLoadState
from .allocator.registry import AllocationRegistry
from .keymaster_operation_fences import FenceTarget
from .keymaster_operation_fences import _current_exclusion_snapshot
from .keymaster_operation_fences import append_operation_fence
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_operation_validation import _authorization_inputs
from .keymaster_operation_validation import _resolve_required_capabilities
from .keymaster_owner_relocation_evidence import RelocationPlan
from .keymaster_owner_relocation_evidence import RelocationRequest
from .keymaster_owner_relocation_evidence import evaluate_relocation

_LOGGER = logging.getLogger(__name__)


async def async_relocate_owner_for_planned_set(
    coordinator: Any, slot: int, identity_key: str, properties: tuple[str, ...]
) -> str | None:
    """Relocate for one planned SET, failing closed on any error."""
    entry = getattr(coordinator, "config_entry", None)
    rc_entry_id = getattr(entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    if not isinstance(rc_entry_id, str) or not rc_entry_id:
        return "intent_unavailable"
    try:
        return await async_relocate_owner_for_set(
            RelocationRequest(coordinator, rc_entry_id, slot, identity_key),
            properties,
        )
    except Exception:
        _LOGGER.debug("Owner relocation failed", exc_info=True)
        return "relocation_evidence_failed"


async def async_relocate_owner_for_set(
    request: RelocationRequest, required_properties: tuple[str, ...]
) -> str | None:
    """Bind the owner to the planned slot, returning a refusal reason if any.

    None means the owner already stands for the slot or now does, or that
    the protected write path is unavailable and will refuse on its own.
    """
    from .allocator.singleton import get_allocator

    hass = request.coordinator.hass
    inputs = _authorization_inputs(hass, request.rc_entry_id)
    allocator = get_allocator(hass)
    if (
        inputs is None
        or allocator is None
        or not inputs.store.uses_async_lock(allocator._lock)
    ):
        return None
    references = ledger_allocation_references(
        inputs.loaded.data, request.rc_entry_id, request.identity_key
    )
    if references is not None and references[2] == request.slot:
        return None
    try:
        plan = evaluate_relocation(request, inputs, allocator)
    except Exception:
        _LOGGER.debug("Owner relocation evidence failed", exc_info=True)
        return "relocation_evidence_failed"
    if not isinstance(plan, RelocationPlan):
        return plan
    if (
        _resolve_required_capabilities(
            hass, inputs, plan.slot, required_properties, allow_native_empty_text=True
        )
        is None
    ):
        return "capability_unavailable"
    result = await _async_commit_relocation(
        request, plan, inputs, allocator, required_properties
    )
    if result.state is not ProtectionLoadState.VALID_V2:
        _LOGGER.debug(
            "Owner relocation commit refused for slot %d: %s",
            plan.slot,
            result.failure_code,
        )
        return "relocation_commit_refused"
    _LOGGER.info(
        "Rental Control entry %s moved a reservation's door code record "
        "from %s to its planned slot %d before programming it",
        request.rc_entry_id,
        "no lock slot" if plan.old_slot is None else f"slot {plan.old_slot}",
        plan.slot,
    )
    return None


async def _async_commit_relocation(
    request: RelocationRequest,
    plan: RelocationPlan,
    inputs: _AuthorizationInputs,
    allocator: Any,
    required_properties: tuple[str, ...],
) -> ProtectionLoadResult:
    """Commit the move, its fence and its release proof in one snapshot."""
    from .allocator.registry_mutation import observation_preflight
    from .allocator.registry_mutation import owner_transition_authorizer
    from .allocator.registry_snapshot import SnapshotCommitHooks
    from .allocator.registry_snapshot import async_commit_registry_snapshot
    from .allocator.registry_snapshot import serialize_exclusion_snapshots

    hass = request.coordinator.hass

    def mutate(candidate: AllocationRegistry) -> None:
        """Move exactly the evaluated owner, refusing any drift."""
        record = candidate.record_for_identity(plan.identity_key)
        if record is None or len(record.owners) != 1:
            raise ValueError("owner_changed")
        owner = record.owners[0]
        if (
            owner.identity_key,
            owner.entry_id,
            owner.lockname,
            owner.slot,
            owner.lock_observed,
        ) != (
            plan.identity_key,
            plan.rc_entry_id,
            plan.old_lockname,
            plan.old_slot,
            False,
        ):
            raise ValueError("owner_changed")
        owner.lockname = plan.lockname
        owner.slot = plan.slot
        candidate.rebuild_index()

    def safety_transition(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Fence the new location through the shared acknowledgement rules."""
        references = ledger_allocation_references(
            data, plan.rc_entry_id, plan.identity_key
        )
        fences = data.get("pending_fences")
        if references is None or references[2] != plan.slot:
            raise ValueError("owner_changed")
        if not isinstance(fences, list) or any(
            fence.get("original_km_entry_id") == plan.keymaster_entry_id
            and fence.get("slot") == plan.slot
            for fence in fences
        ):
            raise ValueError("target_fenced")
        append_operation_fence(
            data,
            FenceTarget(
                keymaster_entry_id=plan.keymaster_entry_id,
                slot=plan.slot,
                rc_entry_id=plan.rc_entry_id,
                owner_reference=references[0],
                allocation_reference=references[1],
                fence_type="allocation",
            ),
            transaction_id,
            generation,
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
            or evaluate_relocation(request, current, allocator) != plan
            or _resolve_required_capabilities(
                hass,
                current,
                plan.slot,
                required_properties,
                allow_native_empty_text=True,
            )
            is None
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
            authorize_owner_transition=owner_transition_authorizer(
                allocator,
                [plan.observation],
                unfenced_moves=frozenset({plan.identity_key}),
            ),
            safety_transition=safety_transition,
            event_loop_preflight=event_loop_preflight,
        ),
    )
