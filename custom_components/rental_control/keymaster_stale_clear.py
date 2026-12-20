# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Choose who carries the clear of a managed slot only stale owners hold.

Rental Control owns every slot of its managed range. When the plan clears
a slot no current reservation stands for, the protected path still needs
a ledger owner bound to that slot to carry the pending-clear fence. The
slot's persisted mapping may name an unrelated reservation, so the
carrier is chosen from what a fresh read of the verified lock shows in
the slot instead. Every owner of the presented code and every owner
bound to the slot must belong to this entry, and none may be a stay in
progress: an operator may override the occupying stay's PIN, and that
override may not be recorded yet. A stay in progress that owns the code
but is bound to another slot only allows the clear when the same fresh
read shows the code in its own slot too: removing this slot's duplicate
leaves the guest's own copy in place. Likewise, an owner bound to this
slot under a stay in progress, a past fingerprint of it or an alias of
either, no longer keeps the slot once the plan gives that stay another
slot, the same fresh read shows the owner's code there, and Keymaster
reports that slot synced to and active on the lock: the guest's copy
stays in their planned slot. Future and ended stays never keep a
slot the plan clears. Nothing is written here; refusals are returned
as reason codes.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .allocator.association_references import ledger_allocation_references
from .allocator.models import AllocationOwner
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .coordinator_helpers import cycle_requests
from .coordinator_helpers import slot_exclusions
from .keymaster_identity import CapabilityRegistryIndex
from .keymaster_live_slot import live_slot_settled
from .keymaster_operation_models import _AuthorizationInputs
from .keymaster_runtime import coordinator_lock_key
from .keymaster_slot_presence import lock_confirms_slot
from .reconciliation import SlotStatus
from .reconciliation.desired import select_eligible_reservations


@dataclass(frozen=True)
class CurrentStays:
    """Identities of the stays in progress and the slots planned for them.

    ``keys`` holds every identity, past fingerprints included; ``slots``
    maps each of them to the slot the plan gave its stay, if any.
    """

    keys: frozenset[str]
    slots: Mapping[str, int] = field(default_factory=dict)


def current_reservation_keys(
    reservations: Iterable[Any], now: datetime
) -> frozenset[str]:
    """Return identities, past fingerprints included, of stays in progress.

    A listed stay whose buffered end has passed is not current, as the
    planner drops it too, unless check-in tracking still protects it. A
    stay whose buffered start is still ahead occupies no slot yet, so an
    operator's PIN in a slot the plan clears is never its override.
    """
    return frozenset(
        key
        for reservation in select_eligible_reservations(list(reservations), now=now)
        if _in_progress(reservation, now)
        for key in (reservation.identity_key, *reservation.fingerprint_history)
    )


def current_reservation_slots(
    reservations: Iterable[Any], now: datetime, selected: Mapping[str, int]
) -> dict[str, int]:
    """Map each identity of a stay in progress to the slot the plan gave it.

    Past fingerprints map to the stay's planned slot as well, so an owner
    recorded under one of them can be traced to where the stay is now. An
    identity two stays in progress claim, or one of an unplanned stay, is
    left out: no slot may stand in for a stay it does not belong to.
    """
    claims: dict[str, set[str]] = {}
    for reservation in select_eligible_reservations(list(reservations), now=now):
        if _in_progress(reservation, now):
            for key in (reservation.identity_key, *reservation.fingerprint_history):
                claims.setdefault(key, set()).add(reservation.identity_key)
    return {
        key: slot
        for key, stays in claims.items()
        if len(stays) == 1 and isinstance(slot := selected.get(next(iter(stays))), int)
    }


def _in_progress(reservation: Any, now: datetime) -> bool:
    """Return whether a stay is checked in or its lock access has begun."""
    start = getattr(reservation, "buffered_start", None) or getattr(
        reservation, "start", None
    )
    return (
        bool(getattr(reservation, "protected_active", False))
        or not isinstance(start, datetime)
        or dt_util.as_utc(start) <= dt_util.as_utc(now)
    )


def stale_clear_carrier(
    coordinator: Any,
    rc_entry_id: str,
    slot: int,
    current: CurrentStays,
    inputs: _AuthorizationInputs,
    allocator: Any,
    planned: str | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(carrier identity, None)`` or ``(None, refusal reason)``.

    ``planned`` is the slot's persisted owner the plan clears. Bound to the
    slot, it carries the clear as before even while its own stay is
    current; every other owner of the code and the slot must be stale.
    """
    from .keymaster_owner_fallback_evidence import _allocator_refusal

    lockname = coordinator_lock_key(coordinator)
    if lockname is None or lockname != inputs.keymaster_entry.entry_id:
        return None, "entry_not_verified"
    reason = _allocator_refusal(allocator, rc_entry_id)
    if reason is not None:
        return None, reason
    registry = allocator._registry
    bound = sorted(
        (
            (item, owner)
            for item in registry.records.values()
            for owner in item.owners
            if owner.lockname == lockname and owner.slot == slot
        ),
        key=lambda pair: pair[1].identity_key,
    )
    targets = {
        current.slots.get(_base_identity(owner.identity_key)) for _item, owner in bound
    }
    reason, codes, usable = _observe(
        coordinator, rc_entry_id, slot, inputs, targets - {None, slot}
    )
    if reason is not None:
        return None, reason
    observed = codes.get(slot, "")
    record = registry.records.get(observed) if observed else None
    if not any(owner.identity_key == planned for _item, owner in bound):
        planned = None
    current_keys = current.keys
    duplicate = _duplicate_owners(bound, slot, codes, usable, current.slots)
    if duplicate and not live_slot_settled(coordinator.hass, lockname, slot, observed):
        # A write to this slot may not have reached its published PIN yet.
        duplicate = frozenset()
    for owner in getattr(record, "owners", ()):
        reason = _code_owner_refusal(owner, rc_entry_id, current_keys, planned)
        if reason == "code_owner_current" and (
            owner.identity_key in duplicate
            or (
                owner.lockname == lockname
                and owner.slot not in (None, slot)
                and codes.get(owner.slot) == observed
            )
        ):
            continue
        if reason is not None:
            return None, reason
    for _item, owner in bound:
        if owner.entry_id != rc_entry_id:
            return None, "slot_owner_other_entry"
        if is_forced_release_hold(owner.identity_key):
            return None, "owner_held"
        if owner.identity_key not in duplicate and _protects_slot(
            owner.identity_key, current_keys, planned
        ):
            return None, "slot_owner_current"
    return _carrier(inputs, rc_entry_id, slot, observed, bound, planned)


def _observe(
    coordinator: Any,
    rc_entry_id: str,
    slot: int,
    inputs: _AuthorizationInputs,
    targets: set[int | None],
) -> tuple[str | None, dict[int, str], frozenset[int]]:
    """Return a refusal, the code each readable managed slot presents, and
    those of the ``targets`` Keymaster reports live with that code."""
    from .allocator.reissue_preview import observe_managed_slots_without_mutation

    identity = cycle_requests.verified_observation_identity(
        coordinator.hass, rc_entry_id
    )
    if identity != (inputs.keymaster_entry.entry_id, inputs.lifecycle.generation):
        return "observation_not_current", {}, frozenset()
    managed = observe_managed_slots_without_mutation(coordinator)
    target = next((item for item in managed if item.slot == slot), None)
    excluded = slot_exclusions.load(coordinator.hass, rc_entry_id)
    if target is None or not target.managed or slot in excluded:
        return "target_unmanaged", {}, frozenset()
    if target.status is SlotStatus.UNKNOWN:
        return "slot_unreadable", {}, frozenset()
    codes = {
        item.slot: item.actual_code
        for item in managed
        if item.managed
        and item.slot not in excluded
        and item.status is not SlotStatus.UNKNOWN
        and item.actual_code
    }
    now = dt_util.as_utc(dt_util.now())
    candidates = [
        item for item in managed if item.slot in codes and item.slot in targets
    ]
    if not candidates:
        return None, codes, frozenset()
    index = CapabilityRegistryIndex.build(coordinator.hass)
    clearing = _clearing_slots(inputs)
    return (
        None,
        codes,
        frozenset(
            item.slot
            for item in candidates
            if item.slot not in clearing
            and _opens(item, now)
            and lock_confirms_slot(
                coordinator.hass,
                inputs.keymaster_entry.entry_id,
                inputs.lifecycle.generation,
                item.slot,
                codes[item.slot],
                index,
            )
        ),
    )


def _clearing_slots(inputs: _AuthorizationInputs) -> frozenset[int]:
    """Return this Keymaster entry's slots a durable reset fence still holds."""
    entry_id = inputs.keymaster_entry.entry_id
    return frozenset(
        fence["slot"]
        for fence in inputs.loaded.data.get("pending_fences", [])
        if validate_pending_fence(fence)
        and fence["original_km_entry_id"] == entry_id
        and fence["fence_type"] == "pending_clear"
    )


def _opens(item: Any, now: datetime) -> bool:
    """Return whether a slot's read shows it enabled and inside its window."""
    if item.enabled is not True:
        return False
    if item.date_range_enabled is False:
        return True
    start, end = item.actual_start, item.actual_end
    return (
        item.date_range_enabled is True
        and isinstance(start, datetime)
        and isinstance(end, datetime)
        and dt_util.as_utc(start) <= now < dt_util.as_utc(end)
    )


def _duplicate_owners(
    bound: list[tuple[Any, AllocationOwner]],
    slot: int,
    codes: Mapping[int, str],
    usable: frozenset[int],
    current_slots: Mapping[str, int],
) -> frozenset[str]:
    """Return owners bound here whose current stay keeps the code elsewhere.

    Such an owner is recorded under a current stay's identity, a past
    fingerprint of it, or an alias recorded for either, while the plan
    gives that stay another managed slot. Only when the same fresh read
    shows the owner's code there, enabled and inside its access window,
    Keymaster reports that slot synced to and active on the lock, and this
    slot shows that code or none,
    is this slot's claim a stale duplicate: the guest keeps the copy in
    the slot planned for them.
    """
    shown = codes.get(slot, "")
    return frozenset(
        owner.identity_key
        for record, owner in bound
        if shown in ("", record.code)
        and (target := current_slots.get(_base_identity(owner.identity_key)))
        is not None
        and target != slot
        and target in usable
        and codes.get(target) == record.code
    )


def _code_owner_refusal(
    owner: AllocationOwner,
    rc_entry_id: str,
    current_keys: frozenset[str],
    planned: str | None,
) -> str | None:
    """Refuse when the presented code still stands for someone current."""
    if owner.entry_id != rc_entry_id:
        return "code_owner_other_entry"
    if is_forced_release_hold(owner.identity_key):
        return "owner_held"
    if _protects_slot(owner.identity_key, current_keys, planned):
        return "code_owner_current"
    return None


def _carrier(
    inputs: _AuthorizationInputs,
    rc_entry_id: str,
    slot: int,
    code: str,
    bound: list[tuple[Any, AllocationOwner]],
    planned: str | None,
) -> tuple[str | None, str | None]:
    """Pick the stale slot owner whose fence will carry the clear."""
    data = inputs.loaded.data
    references: dict[str, AllocationOwner] = {}
    for _record, owner in bound:
        found = ledger_allocation_references(data, rc_entry_id, owner.identity_key)
        if found is not None and found[2] == slot:
            references[found[0]] = owner
    fences = [
        fence
        for fence in data.get("pending_fences", [])
        if validate_pending_fence(fence)
        and fence["original_km_entry_id"] == inputs.keymaster_entry.entry_id
        and fence["slot"] == slot
    ]
    if any(
        fence["rc_entry_id"] != rc_entry_id or fence["owner_ref"] not in references
        for fence in fences
    ):
        return None, "target_fenced"
    clearing = [
        references[fence["owner_ref"]]
        for fence in fences
        if fence["fence_type"] == "pending_clear"
    ]
    if clearing:
        return clearing[0].identity_key, None
    fenceable = {owner.identity_key for owner in references.values()}
    ranked = sorted(
        (
            owner.identity_key != planned,
            is_observed_alias(owner.identity_key),
            record.code != code,
            owner.identity_key,
        )
        for record, owner in bound
        if owner.identity_key in fenceable
    )
    if not ranked:
        return None, "clear_unowned"
    return ranked[0][3], None


def _protects_slot(
    identity_key: str, current_keys: frozenset[str], planned: str | None
) -> bool:
    """Return whether an owner's current stay keeps the slot's code.

    Only the planned owner itself is left to the plan; an observed alias
    records an operator's code for its stay and protects it like any
    other current reservation's record.
    """
    if identity_key == planned:
        return False
    return _base_identity(identity_key) in current_keys


def _base_identity(identity_key: str) -> str:
    """Return the reservation an observed alias was recorded for."""
    if is_observed_alias(identity_key):
        return identity_key.split(":", 1)[0]
    return identity_key
