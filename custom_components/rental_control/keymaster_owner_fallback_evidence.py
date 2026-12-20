# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Find stale ledger bookkeeping that alone keeps a guest's code off the lock.

The owner relocation refuses a planned SET when the ledger says the
reservation's owner, or another owner of the planned slot, was seen on
the lock, or when the owner holds an allocation fence at a slot other
than its own. Those are bookkeeping facts, and a fresh read of the
planned slot decides them per slot: a claim or same-entry allocation
fence of the planned slot is stale once that slot is read empty, even
while the owner's code is still shown in another slot. Pending clears
and fences from other entries or operations still refuse.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .allocator import recovery
from .allocator.association_references import ledger_allocation_references
from .allocator.association_references import ledger_owner_reference
from .allocator.models import AllocationOwner
from .allocator.models import AllocationRecord
from .allocator.models import CycleObservation
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .allocator.store import code_ref_for
from .allocator.store import decode_code
from .coordinator_helpers import slot_exclusions
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_owner_relocation_evidence import RelocationRequest
from .keymaster_owner_relocation_evidence import _observe
from .keymaster_owner_relocation_evidence import _owner
from .keymaster_owner_relocation_evidence import _slot_refusal
from .keymaster_owner_relocation_evidence import reserves_source_code
from .keymaster_runtime import coordinator_lock_key

# Relocation refusals that only describe ledger bookkeeping, never the lock.
FALLBACK_REASONS = frozenset(
    {
        "owner_observed",
        "owner_unfenced",
        "relocation_commit_refused",
        "target_claimed",
        "target_fenced",
    }
)


@dataclass(frozen=True, slots=True)
class StaleBookkeeping:
    """Stale ledger facts a fresh read of the verified lock disproves."""

    rc_entry_id: str
    keymaster_entry_id: str
    lockname: str
    unseen_owners: tuple[str, ...]
    stale_fences: tuple[str, ...]
    observation: CycleObservation


def evaluate_stale_bookkeeping(
    request: RelocationRequest,
    inputs: _AuthorizationInputs,
    allocator: Any,
) -> StaleBookkeeping | str | None:
    """Return the stale facts, None when there are none, or a refusal."""
    lockname = coordinator_lock_key(request.coordinator)
    keymaster_entry_id = inputs.keymaster_entry.entry_id
    if lockname is None or lockname != keymaster_entry_id:
        return "entry_not_verified"
    reason = _allocator_refusal(allocator, request.rc_entry_id)
    if reason is not None:
        return reason
    record = allocator._registry.record_for_identity(request.identity_key)
    owner = _owner(record, request)
    if record is None or owner is None:
        return "owner_missing"
    if (
        len(record.owners) != 1
        or is_observed_alias(owner.identity_key)
        or is_forced_release_hold(owner.identity_key)
    ):
        return "owner_shared"
    if owner.lockname not in (None, lockname):
        return "owner_other_lock"
    observation = _observe(request, inputs, lockname)
    if isinstance(observation, str):
        return observation
    reason = _slot_refusal(request, record, owner, observation)
    if reason is not None:
        return reason
    fences = _stale_fences(request, inputs, allocator, owner, observation)
    if isinstance(fences, str):
        return fences
    unseen = _stale_sightings(
        allocator, (record, owner), lockname, request, observation
    )
    if isinstance(unseen, str):
        return unseen
    if not fences and not unseen:
        return None
    return StaleBookkeeping(
        rc_entry_id=request.rc_entry_id,
        keymaster_entry_id=keymaster_entry_id,
        lockname=lockname,
        unseen_owners=unseen,
        stale_fences=fences,
        observation=observation,
    )


def _allocator_refusal(allocator: Any, rc_entry_id: str) -> str | None:
    """Refuse while the registry or the entry's adoption is not settled."""
    if (
        getattr(allocator, "_registry_lost", True)
        or getattr(allocator, "_registry_missing", True)
        or not getattr(allocator, "_protection_required", False)
    ):
        return "registry_unavailable"
    if (
        rc_entry_id in allocator._pending_adoption
        or rc_entry_id in allocator._readoption_barriers
        or recovery.adoption_blocks(allocator, rc_entry_id)
    ):
        return "adoption_pending"
    return None


def _stale_fences(
    request: RelocationRequest,
    inputs: _AuthorizationInputs,
    allocator: Any,
    owner: AllocationOwner,
    observation: CycleObservation,
) -> tuple[str, ...] | str:
    """Return the owner's allocation fences at freshly read slots it left.

    An allocation fence for this exact owner and allocation may also be
    stale at the planned slot, but only after the caller has freshly proved
    that slot empty, so the owner's code is not in it. Pending clears and
    every other target fence still refuse.
    """
    data = inputs.loaded.data
    fences, holds = data.get("pending_fences"), data.get("holds")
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
    if references is None and owner.slot is not None:
        return "owner_invalid"
    owner_ref, allocation_ref = (
        references[:2]
        if references is not None
        else (
            None,
            None,
        )
    )
    keymaster_entry_id = inputs.keymaster_entry.entry_id
    readable = observation.managed_slots - observation.unreadable_slots
    readable -= set(slot_exclusions.load(request.coordinator.hass, request.rc_entry_id))
    stale: list[str] = []
    for fence in fences:
        if not validate_pending_fence(fence):
            return "safety_history_invalid"
        same_lock = fence["original_km_entry_id"] == keymaster_entry_id
        if same_lock and fence["slot"] == request.slot:
            if fence["fence_type"] != "allocation":
                return "target_fenced"
            if fence["rc_entry_id"] != request.rc_entry_id:
                return "target_fenced"
            if fence["slot"] not in readable:
                return "target_fenced"
            if not _allocation_fence_owner_code_absent(
                fence, data, allocator, observation
            ):
                return "target_fenced"
            stale.append(fence["fence_id"])
            continue
        owner_fence = (
            owner_ref is not None
            and fence["rc_entry_id"] == request.rc_entry_id
            and fence["owner_ref"] == owner_ref
        )
        own = owner_fence and fence["allocation_ref"] == allocation_ref
        if (owner_fence and fence["fence_type"] != "allocation") or (
            same_lock
            and fence["slot"] == owner.slot
            and fence["fence_type"] == "pending_clear"
        ):
            return "source_pending_clear"
        if owner_fence and not own:
            return "owner_unfenced"
        if not own or (same_lock and fence["slot"] == owner.slot):
            continue
        if not same_lock:
            return "owner_unfenced"
        if fence["slot"] not in readable:
            return "source_unreadable"
        stale.append(fence["fence_id"])
    return tuple(stale)


def _allocation_fence_owner_code_absent(
    fence: dict[str, Any],
    data: dict[str, Any],
    allocator: Any,
    observation: CycleObservation,
) -> bool:
    """Prove a same-entry allocation fence's exact code absent from its slot."""
    ledger = data.get("ledger")
    records = ledger.get("records") if isinstance(ledger, dict) else None
    if not isinstance(records, list):
        return False
    matching = [
        (record, owner)
        for record in records
        if isinstance(record, dict) and isinstance(record.get("owners"), list)
        for owner in record["owners"]
        if isinstance(owner, dict)
        and owner.get("entry_id") == fence["rc_entry_id"]
        and ledger_owner_reference(data, record, owner) == fence["owner_ref"]
    ]
    if len(matching) != 1:
        return False
    ledger_record, owner = matching[0]
    identity_key = owner.get("identity_key")
    if (
        not isinstance(identity_key, str)
        or is_observed_alias(identity_key)
        or is_forced_release_hold(identity_key)
    ):
        return False
    references = ledger_allocation_references(data, fence["rc_entry_id"], identity_key)
    if references != (
        fence["owner_ref"],
        fence["allocation_ref"],
        fence["slot"],
    ):
        return False
    record = allocator._registry.record_for_identity(identity_key)
    encoded_code = ledger_record.get("encoded_code")
    encoding_salt = ledger_record.get("encoding_salt_value")
    code_ref_salt = data["ledger"].get("code_ref_salt")
    if (
        not isinstance(encoded_code, str)
        or not encoded_code
        or not isinstance(encoding_salt, str)
        or not encoding_salt
        or not isinstance(code_ref_salt, str)
        or not code_ref_salt
    ):
        return False
    try:
        expected_code_ref = code_ref_for(
            decode_code(encoded_code, encoding_salt), code_ref_salt
        )
    except Exception:
        return False
    return bool(
        record is not None
        and record.code_ref == expected_code_ref
        and observation.slot_codes.get(fence["slot"]) != record.code
    )


def _stale_sightings(
    allocator: Any,
    moving: tuple[AllocationRecord, AllocationOwner],
    lockname: str,
    request: RelocationRequest,
    observation: CycleObservation,
) -> tuple[str, ...] | str:
    """Return owners recorded as seen on the lock whose codes are now gone.

    Only the reservation's own owner and this entry's owners and observed
    aliases of the planned slot qualify. A hold of the planned slot, a
    hold or alias of the reservation, one reserving the moving code at its
    old slot or another entry's claim to the planned slot refuses, as in
    the relocation's own claim check.
    """
    moving_record, owner = moving
    unseen = [owner.identity_key] if owner.lock_observed else []
    for record in allocator._registry.records.values():
        for other in record.owners:
            if other is owner:
                continue
            physical = is_observed_alias(other.identity_key) or (
                is_forced_release_hold(other.identity_key)
            )
            if physical and other.identity_key.startswith(f"{owner.identity_key}:"):
                return "owner_held"
            if other.lockname != lockname:
                continue
            if physical and reserves_source_code(record, moving_record, other, owner):
                return "source_held"
            if other.slot != request.slot:
                continue
            stale = _stale_claim(record, other, request, observation)
            if is_forced_release_hold(other.identity_key) or (
                (physical or other.lock_observed) and not stale
            ):
                return "target_claimed"
            if other.lock_observed:
                unseen.append(other.identity_key)
    return tuple(unseen)


def _stale_claim(
    record: AllocationRecord,
    other: AllocationOwner,
    request: RelocationRequest,
    observation: CycleObservation,
) -> bool:
    """Return whether the fresh read of the planned slot disproves a claim."""
    return (
        other.entry_id == request.rc_entry_id
        and request.slot in observation.managed_slots
        and request.slot not in observation.unreadable_slots
        and observation.slot_codes.get(request.slot) != record.code
    )
