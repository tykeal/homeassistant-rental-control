# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Decide whether a ledger owner may move to the slot its plan writes.

A reservation's ledger owner records the lock and slot it was first
allocated for. When the desired plan later places the reservation in
another managed slot of the same verified lock, or the owner lost its
location in a lock-link change, the verified write path refuses the
slot because the owner does not stand for it. The owner may move only
when current evidence proves the move cannot strand or overwrite a
programmed code: every uncertain fact refuses with a fixed reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .allocator import recovery
from .allocator.association_references import ledger_allocation_references
from .allocator.models import AllocationOwner
from .allocator.models import AllocationRecord
from .allocator.models import CycleObservation
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .coordinator_helpers import cycle_requests
from .coordinator_helpers import slot_exclusions
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_runtime import coordinator_lock_key
from .reconciliation import SlotStatus


@dataclass(frozen=True, slots=True)
class RelocationPlan:
    """One owner's verified move from its ledger location to a planned slot."""

    rc_entry_id: str
    identity_key: str
    keymaster_entry_id: str
    lockname: str
    slot: int
    old_lockname: str | None
    old_slot: int | None
    observation: CycleObservation


@dataclass(frozen=True, slots=True)
class RelocationRequest:
    """The planned write a relocation is evaluated for."""

    coordinator: Any
    rc_entry_id: str
    slot: int
    identity_key: str


def evaluate_relocation(
    request: RelocationRequest,
    inputs: _AuthorizationInputs,
    allocator: Any,
) -> RelocationPlan | str | None:
    """Return a safe move, None when none is needed, or why it is refused."""
    lockname = coordinator_lock_key(request.coordinator)
    keymaster_entry_id = inputs.keymaster_entry.entry_id
    if lockname is None or lockname != keymaster_entry_id:
        return "entry_not_verified"
    record = allocator._registry.record_for_identity(request.identity_key)
    owner = _owner(record, request)
    if record is None or owner is None:
        return "owner_missing"
    if owner.lockname == lockname and owner.slot == request.slot:
        return None
    reason = _owner_refusal(allocator, record, owner, lockname, request)
    if reason is not None:
        return reason
    observation = _observe(request, inputs, lockname)
    if isinstance(observation, str):
        return observation
    reason = _slot_refusal(request, record, owner, observation) or _safety_refusal(
        request, inputs, owner
    )
    if reason is not None:
        return reason
    return RelocationPlan(
        rc_entry_id=request.rc_entry_id,
        identity_key=request.identity_key,
        keymaster_entry_id=keymaster_entry_id,
        lockname=lockname,
        slot=request.slot,
        old_lockname=owner.lockname,
        old_slot=owner.slot,
        observation=observation,
    )


def _owner(
    record: AllocationRecord | None, request: RelocationRequest
) -> AllocationOwner | None:
    """Return this entry's single owner of the identity, if it exists."""
    if record is None:
        return None
    owners = [
        item for item in record.owners if item.identity_key == request.identity_key
    ]
    if len(owners) != 1 or owners[0].entry_id != request.rc_entry_id:
        return None
    return owners[0]


def _owner_refusal(
    allocator: Any,
    record: AllocationRecord,
    owner: AllocationOwner,
    lockname: str,
    request: RelocationRequest,
) -> str | None:
    """Refuse moves the allocator state or owner shape cannot vouch for."""
    if (
        getattr(allocator, "_registry_lost", True)
        or getattr(allocator, "_registry_missing", True)
        or not getattr(allocator, "_protection_required", False)
    ):
        return "registry_unavailable"
    if (
        request.rc_entry_id in allocator._pending_adoption
        or request.rc_entry_id in allocator._readoption_barriers
        or recovery.adoption_blocks(allocator, request.rc_entry_id)
    ):
        return "adoption_pending"
    if (
        len(record.owners) != 1
        or is_observed_alias(owner.identity_key)
        or is_forced_release_hold(owner.identity_key)
    ):
        return "owner_shared"
    if (owner.lockname is None) != (owner.slot is None):
        return "owner_invalid"
    if owner.lockname is not None and owner.lockname != lockname:
        return "owner_other_lock"
    if owner.lock_observed:
        return "owner_observed"
    return _claim_refusal(allocator, record, owner, lockname, request)


def reserves_source_code(
    other_record: AllocationRecord,
    record: AllocationRecord,
    other: AllocationOwner,
    owner: AllocationOwner,
) -> bool:
    """Return whether a physical owner reserves the moving code at its slot.

    An observed alias or forced-release hold at the owner's old slot only
    depends on that slot when it stands for the code being moved. One for
    another code (an operator's manual code adopted there) keeps
    reserving that code wherever the reservation's owner goes.
    """
    return (
        owner.slot is not None
        and other.slot == owner.slot
        and other_record.code == record.code
    )


def _claim_refusal(
    allocator: Any,
    record: AllocationRecord,
    owner: AllocationOwner,
    lockname: str,
    request: RelocationRequest,
) -> str | None:
    """Refuse when another live claim or hold depends on either slot."""
    hold_prefix = f"{request.identity_key}:"
    for other_record in allocator._registry.records.values():
        for other in other_record.owners:
            if other is owner:
                continue
            physical = is_observed_alias(other.identity_key) or is_forced_release_hold(
                other.identity_key
            )
            if physical and other.identity_key.startswith(hold_prefix):
                return "owner_held"
            if other.lockname != lockname:
                continue
            if other.slot == request.slot and (
                other.lock_observed
                or (physical and not _unseen_alias(other, request.rc_entry_id))
            ):
                return "target_claimed"
            if physical and reserves_source_code(other_record, record, other, owner):
                return "source_held"
    return None


def _unseen_alias(owner: AllocationOwner, rc_entry_id: str) -> bool:
    """Return whether an alias of this entry is recorded as no longer seen.

    A fresh read of its slot disproved it; the target slot is still read
    free and empty before any move is committed.
    """
    return (
        is_observed_alias(owner.identity_key)
        and owner.entry_id == rc_entry_id
        and not owner.lock_observed
    )


def _observe(
    request: RelocationRequest, inputs: _AuthorizationInputs, lockname: str
) -> CycleObservation | str:
    """Read the managed slots fresh, bound to the current verified lifecycle."""
    from .allocator.reissue_preview import observe_managed_slots_without_mutation

    identity = cycle_requests.verified_observation_identity(
        request.coordinator.hass, request.rc_entry_id
    )
    if identity is None or identity != (
        inputs.keymaster_entry.entry_id,
        inputs.lifecycle.generation,
    ):
        return "observation_not_current"
    managed = observe_managed_slots_without_mutation(request.coordinator)
    target = next((item for item in managed if item.slot == request.slot), None)
    excluded = slot_exclusions.load(request.coordinator.hass, request.rc_entry_id)
    if target is None or not target.managed or request.slot in excluded:
        return "target_unmanaged"
    if target.status is not SlotStatus.FREE or target.actual_code is not None:
        return "target_not_free"
    return cycle_requests.build_cycle_observation(
        request.rc_entry_id,
        lockname,
        managed,
        keymaster_entry_id=identity[0],
        keymaster_generation=identity[1],
    )


def _slot_refusal(
    request: RelocationRequest,
    record: AllocationRecord,
    owner: AllocationOwner,
    observation: CycleObservation,
) -> str | None:
    """Require the code provably absent from the lock and a readable old slot.

    An unreadable managed slot could hold the booking's code, so absence
    is only proven when every managed slot the operator has not excluded
    was read, as for every other allocator gate.
    """
    if record.code in observation.observed_codes:
        return "code_observed"
    excluded = slot_exclusions.load(request.coordinator.hass, request.rc_entry_id)
    if owner.slot is not None:
        if (
            owner.slot not in observation.managed_slots
            or owner.slot in observation.unreadable_slots
            or owner.slot in excluded
        ):
            return "source_unreadable"
    if observation.unreadable_slots.difference(excluded):
        return "slots_unreadable"
    return None


def _safety_refusal(
    request: RelocationRequest,
    inputs: _AuthorizationInputs,
    owner: AllocationOwner,
) -> str | None:
    """Refuse while durable fences or rebind holds govern either slot."""
    data = inputs.loaded.data
    fences = data.get("pending_fences")
    holds = data.get("holds")
    if not isinstance(fences, list) or not isinstance(holds, list):
        return "safety_history_invalid"
    if any(
        isinstance(hold, dict)
        and hold.get("kind") == "association_rebind"
        and hold.get("rc_entry_id") == request.rc_entry_id
        for hold in holds
    ):
        return "rebind_hold"
    references = ledger_allocation_references(
        data, request.rc_entry_id, request.identity_key
    )
    keymaster_entry_id = inputs.keymaster_entry.entry_id
    fenced = own_any = False
    for fence in fences:
        if not validate_pending_fence(fence):
            return "safety_history_invalid"
        own_any = own_any or (
            references is not None and fence["owner_ref"] == references[0]
        )
        if fence["original_km_entry_id"] != keymaster_entry_id:
            continue
        if fence["slot"] == request.slot:
            return "target_fenced"
        own = references is not None and fence["owner_ref"] == references[0]
        if (own and fence["fence_type"] != "allocation") or (
            fence["slot"] == owner.slot and fence["fence_type"] == "pending_clear"
        ):
            return "source_pending_clear"
        fenced = fenced or (own and fence["slot"] == owner.slot)
    if owner.slot is None:
        return None
    if references is None:
        return "owner_invalid"
    # The release guard binds a lock-bound owner's release to its own
    # allocation fence. An owner that never held any fence and was not
    # seen on the lock, whose code ``_slot_refusal`` proved absent from
    # every readable managed slot including its own, holds nothing on the
    # lock, so its move is bound to the verified lifecycle instead. Any
    # other unfenced owner stays put.
    if fenced or not (own_any or owner.lock_observed):
        return None
    return "owner_unfenced"
