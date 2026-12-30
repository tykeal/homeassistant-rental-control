# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile slot bookkeeping with a fresh verified read before each plan.

Rental Control owns every slot of its managed range, so for each managed
slot a fresh read of the verified lock, bound to the current Keymaster
lifecycle, is the truth about that slot. The ledger may still say
otherwise: an owner recorded as seen in a slot that now shows another
code or none, a pending clear of a slot read empty, or an allocation
fence of an owner whose code the slot does not hold. Left alone, such
bookkeeping refuses the plan's writes on every refresh. This step runs
once per refresh, before the plan is applied, and corrects exactly that
bookkeeping in one protected snapshot:

* a pending clear of a slot read empty is resolved as confirmed;
* an allocation fence left at a slot its owner is no longer bound to is
  resolved once the slot does not show that owner's code, and one whose
  owner is unknown once the slot is read empty (a fence of an owner still
  bound to the slot stays: it proves that owner's later release);
* an owner recorded as seen in a slot whose read disproves it is
  recorded as no longer seen.

Only this entry's records on its verified lock are touched, only for
readable managed slots the operator has not excluded and no operation
of this entry is in flight for. Nothing is written to the lock here.
"""

from __future__ import annotations

import logging
from typing import Any

from .allocator.models import ProtectionLoadState
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .allocator.sibling_fences import _carriers_at
from .const import DOMAIN
from .coordinator_helpers import cycle_requests
from .coordinator_helpers import slot_exclusions
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_owner_fallback_evidence import StaleBookkeeping
from .keymaster_owner_fallback_evidence import _allocator_refusal
from .keymaster_runtime import coordinator_lock_key
from .keymaster_slot_operations import _LOCKS_KEY
from .reconciliation import SlotStatus

_LOGGER = logging.getLogger(__name__)


async def async_reconcile_slot_reads(coordinator: Any, rc_entry_id: str) -> str | None:
    """Correct bookkeeping fresh slot reads disprove; return a refusal.

    None means the ledger already agreed with the lock or was corrected.
    """
    from .allocator.singleton import get_allocator
    from .keymaster_operation_validation import _authorization_inputs
    from .keymaster_owner_fallback import async_commit_stale_bookkeeping

    hass = coordinator.hass
    inputs = _authorization_inputs(hass, rc_entry_id)
    allocator = get_allocator(hass)
    if (
        inputs is None
        or allocator is None
        or not inputs.store.uses_async_lock(allocator._lock)
    ):
        return "intent_unavailable"
    plan = evaluate_slot_reads(coordinator, rc_entry_id, inputs, allocator)
    if plan is None or isinstance(plan, str):
        return plan
    result = await async_commit_stale_bookkeeping(
        hass,
        plan,
        inputs,
        allocator,
        lambda current: evaluate_slot_reads(
            coordinator, rc_entry_id, current, allocator
        ),
    )
    if result.state is not ProtectionLoadState.VALID_V2:
        _LOGGER.debug("Slot read reconciliation refused: %s", result.failure_code)
        return "relocation_commit_refused"
    await _release_confirmed_clears(
        coordinator, inputs.loaded.data["pending_fences"], plan.stale_fences
    )
    _LOGGER.info(
        "Rental Control entry %s corrected door code records that fresh lock "
        "reads disproved (%d fences, %d sightings)",
        rc_entry_id,
        len(plan.stale_fences),
        len(plan.unseen_owners),
    )
    return None


def evaluate_slot_reads(
    coordinator: Any,
    rc_entry_id: str,
    inputs: _AuthorizationInputs,
    allocator: Any,
) -> StaleBookkeeping | str | None:
    """Return the bookkeeping fresh reads disprove, None, or a refusal."""
    from .allocator.reissue_preview import observe_managed_slots_without_mutation

    lockname = coordinator_lock_key(coordinator)
    keymaster_entry_id = inputs.keymaster_entry.entry_id
    if lockname is None or lockname != keymaster_entry_id:
        return "entry_not_verified"
    reason = _allocator_refusal(allocator, rc_entry_id)
    if reason is not None:
        return reason
    identity = cycle_requests.verified_observation_identity(
        coordinator.hass, rc_entry_id
    )
    if identity != (keymaster_entry_id, inputs.lifecycle.generation):
        return "observation_not_current"
    data = inputs.loaded.data
    fences = data.get("pending_fences")
    if not isinstance(fences, list) or not all(map(validate_pending_fence, fences)):
        return "safety_history_invalid"
    managed = observe_managed_slots_without_mutation(coordinator)
    observation = cycle_requests.build_cycle_observation(
        rc_entry_id,
        lockname,
        managed,
        keymaster_entry_id=identity[0],
        keymaster_generation=identity[1],
    )
    skipped = set(slot_exclusions.load(coordinator.hass, rc_entry_id))
    skipped |= _slots_in_flight(coordinator, keymaster_entry_id)
    reads = {
        item.slot: item.actual_code or ""
        for item in managed
        if item.managed
        and item.slot not in skipped
        and not cycle_requests.is_unreadable(item)
    }
    empty = {
        item.slot
        for item in managed
        if item.slot in reads
        and item.status is SlotStatus.FREE
        and not reads[item.slot]
    }
    scope = (rc_entry_id, lockname, reads, empty)
    stale = _stale_fences(allocator, data, fences, scope)
    unseen = _unseen_owners(allocator, scope)
    if not stale and not unseen:
        return None
    return StaleBookkeeping(
        rc_entry_id=rc_entry_id,
        keymaster_entry_id=keymaster_entry_id,
        lockname=lockname,
        unseen_owners=unseen,
        stale_fences=stale,
        observation=observation,
    )


def _slots_in_flight(coordinator: Any, keymaster_entry_id: str) -> set[int]:
    """Return slots an operation of any entry is running for on this lock.

    A clear left unconfirmed keeps only a local token, not a running
    operation, so its slot is still reconciled from the fresh read.
    """
    overrides = getattr(coordinator, "event_overrides", None)
    pending = getattr(overrides, "_slot_operations_pending", None)
    slots: set[int] = set()
    if isinstance(pending, dict):
        slots.update(slot for slot, count in pending.items() if count)
    domain_data = getattr(coordinator.hass, "data", {}).get(DOMAIN)
    locks = domain_data.get(_LOCKS_KEY) if isinstance(domain_data, dict) else None
    for (lock_entry_id, slot), state in (locks or {}).items():
        if lock_entry_id == keymaster_entry_id and (
            state.claims or state.lock.locked()
        ):
            slots.add(slot)
    return slots


async def _release_confirmed_clears(
    coordinator: Any, fences: list[dict[str, Any]], resolved: tuple[str, ...]
) -> None:
    """Drop the local pending-clear token of each slot whose clear was confirmed."""
    overrides = getattr(coordinator, "event_overrides", None)
    if overrides is None:
        return
    slots = {
        fence["slot"]
        for fence in fences
        if fence["fence_id"] in resolved and fence["fence_type"] == "pending_clear"
    }
    async with overrides._lock:
        for slot in slots:
            if slot in overrides._pending_clear_slots and not (
                overrides._slot_operations_pending.get(slot)
            ):
                overrides.release_pending_clear_slot(slot, coordinator)


def _stale_fences(
    allocator: Any,
    data: dict[str, Any],
    fences: list[dict[str, Any]],
    scope: tuple[str, str, dict[int, str], set[int]],
) -> tuple[str, ...]:
    """Return this entry's fences the fresh read of their slot disproves.

    A fence of an owner still bound to its slot is kept as release proof,
    except an observed alias's on a slot read empty: an alias never moves,
    so its fence would block the slot for good while its code reservation
    and any copy elsewhere on the lock are kept by the alias itself.
    """
    rc_entry_id, lockname, reads, empty = scope
    registry = allocator._registry
    stale: list[str] = []
    for fence in fences:
        slot = fence["slot"]
        if (
            fence["rc_entry_id"] != rc_entry_id
            or fence["original_km_entry_id"] != lockname
            or slot not in reads
        ):
            continue
        if fence["fence_type"] != "allocation":
            if fence["fence_type"] == "pending_clear" and slot in empty:
                stale.append(fence["fence_id"])
            continue
        identity = _carriers_at(data, (rc_entry_id, lockname, slot)).get(
            fence["owner_ref"]
        )
        code = registry.code_for_identity(identity) if identity else None
        if identity is None or code is None:
            if slot in empty:
                stale.append(fence["fence_id"])
            continue
        if code != reads[slot] and (
            not _bound(registry, identity, lockname, slot)
            or (slot in empty and is_observed_alias(identity))
        ):
            stale.append(fence["fence_id"])
    return tuple(stale)


def _bound(registry: Any, identity: str, lockname: str, slot: int) -> bool:
    """Return whether the identity's owner is still bound to the slot."""
    record = registry.record_for_identity(identity)
    return any(
        owner.identity_key == identity
        and (owner.lockname, owner.slot) == (lockname, slot)
        for owner in getattr(record, "owners", ())
    )


def _unseen_owners(
    allocator: Any,
    scope: tuple[str, str, dict[int, str], set[int]],
) -> tuple[str, ...]:
    """Return owners recorded as seen in a slot whose fresh read disproves it.

    A sighting is about the owner's own slot only, as in
    ``release_guard.refresh_owner_observed``; a copy of the code in another
    slot never makes the claim to this one true.
    """
    rc_entry_id, lockname, reads, _empty = scope
    unseen: list[str] = []
    for record in allocator._registry.records.values():
        for owner in record.owners:
            if (
                owner.entry_id == rc_entry_id
                and owner.lockname == lockname
                and owner.slot in reads
                and owner.lock_observed
                and not is_forced_release_hold(owner.identity_key)
                and reads[owner.slot] != record.code
            ):
                unseen.append(owner.identity_key)
    return tuple(sorted(unseen))
