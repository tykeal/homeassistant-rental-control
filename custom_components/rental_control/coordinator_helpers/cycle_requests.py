# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Build the allocator cycle inputs from one entry's observed lock state."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import Any
import uuid

from homeassistant.util import dt

from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.models import AdoptionRequest
from ..allocator.models import AllocationOrigin
from ..allocator.models import AllocationRequest
from ..allocator.models import CycleObservation
from ..allocator.models import ProtectionAuthorizationState
from ..allocator.registry import issuance_owners
from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..keymaster_lifecycle import get_keymaster_lifecycle
from ..reconciliation import SlotStatus
from ..reconciliation import compute_desired_plan
from ..reconciliation.desired import select_eligible_reservations
from ..reconciliation.ownership import owned_slot_claims
from . import reissue
from .models import ObservedSlotQuery
from .reissue import ReissueSuppression
from .slot_matching import find_observed_slot

if TYPE_CHECKING:
    from ..reconciliation import ManagedSlot
    from ..reconciliation import Reservation

_LOGGER = logging.getLogger(__name__)
_ISSUED_ORIGINS = {
    origin.value: origin
    for origin in (AllocationOrigin.PREFERRED, AllocationOrigin.COLLISION_RESOLVED)
}


def active_keys(reservations: list[Reservation], lockname: str | None) -> set[str]:
    """Return the identities whose codes the allocator keeps this cycle.

    On a lock an ended stay gives up its slot like a checked-out one, so
    it is not kept active; a lockless entry keeps every listed stay.
    """
    kept = select_eligible_reservations(
        reservations,
        include_checked_out=lockname is None,
        now=dt.now() if lockname is not None else None,
    )
    return {reservation.identity_key for reservation in kept}


def annotate_code_owners(
    allocator: object,
    entry_id: str,
    lockname: str | None,
    managed_slots: list[ManagedSlot],
) -> None:
    """Record each slot's lock-observed registry owners for the planner."""
    registry = getattr(allocator, "_registry", None)
    records = getattr(registry, "records", None)
    if not isinstance(records, dict):
        return
    for slot in managed_slots:
        record = records.get(slot.actual_code) if slot.actual_code else None
        slot.code_owner_keys = frozenset(
            owner.identity_key
            for owner in (issuance_owners(record) if record is not None else ())
            if lockname is not None
            and owner.entry_id == entry_id
            and owner.lockname == lockname
            and owner.slot == slot.slot
            and owner.lock_observed
        )


UNREADABLE_REASON = "unreadable"


def is_unreadable(slot: ManagedSlot) -> bool:
    """Return whether the lock could not report ``slot``'s contents.

    A slot RC is clearing is planned as pending-clear even when it is
    unreadable, but it stays unreadable for allocation so its code is
    still reserved.
    """
    return slot.status is SlotStatus.UNKNOWN or (
        slot.status is SlotStatus.PENDING_CLEAR
        and slot.blocked_reason == UNREADABLE_REASON
    )


def build_cycle_observation(
    entry_id: str,
    lockname: str | None,
    managed_slots: list[ManagedSlot],
    *,
    keymaster_entry_id: str | None = None,
    keymaster_generation: int | None = None,
) -> CycleObservation:
    """Build the allocator's physical-state observation for this entry."""
    managed = [slot for slot in managed_slots if slot.managed]
    observed_codes: dict[str, int] = {}
    slot_codes: dict[int, str] = {}
    unreadable = frozenset(slot.slot for slot in managed if is_unreadable(slot))
    for slot in managed:
        if slot.actual_code is not None and slot.slot not in unreadable:
            observed_codes.setdefault(slot.actual_code, slot.slot)
            slot_codes[slot.slot] = slot.actual_code
    return CycleObservation(
        entry_id=entry_id,
        lockname=lockname,
        managed_slots=frozenset(slot.slot for slot in managed),
        observed_codes=observed_codes,
        unreadable_slots=unreadable,
        keymaster_entry_id=keymaster_entry_id,
        keymaster_generation=keymaster_generation,
        slot_codes=slot_codes,
    )


def verified_observation_identity(
    hass: Any, rc_entry_id: str
) -> tuple[str, int] | None:
    """Return the current acknowledged Keymaster identity and lifecycle epoch."""
    domain_data = getattr(hass, "data", {}).get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    store = domain_data.get(PROTECTED_REGISTRY_STORE)
    if store is None:
        return None
    loaded = getattr(store, "loaded_result", None)
    if (
        getattr(store, "authorization_state", None)
        is not ProtectionAuthorizationState.READY
        or loaded is None
        or loaded.data is None
    ):
        return None
    entry = hass.config_entries.async_get_entry(rc_entry_id)
    if entry is None:
        return None
    from ..keymaster_runtime import keymaster_runtime_enabled

    if not keymaster_runtime_enabled(entry.data):
        return None
    configured = AssociationTuple.from_config(entry.data)
    acknowledged = store.association_for_entry(rc_entry_id)
    if (
        configured is None
        or configured != acknowledged
        or configured.mode is not AssociationMode.VERIFIED
        or configured.verified_keymaster_entry_id is None
    ):
        return None
    lifecycle = get_keymaster_lifecycle(hass, rc_entry_id)
    if (
        lifecycle is None
        or lifecycle.keymaster_entry_id != configured.verified_keymaster_entry_id
        or not lifecycle.current
    ):
        return None
    return lifecycle.keymaster_entry_id, lifecycle.generation


def build_adoption_requests(
    entry_id: str,
    lockname: str | None,
    code_length: int,
    managed_slots: list[ManagedSlot],
    reservations: list[Reservation],
    suppression: ReissueSuppression | None = None,
) -> list[AdoptionRequest]:
    """Return adoption requests for reservations with readable physical codes."""
    suppression = suppression or ReissueSuppression()
    if lockname is None:
        return []
    requests = reissue.AdoptionRequests()
    live = active_keys(reservations, lockname)
    owned = {
        key: slot
        for slot, key in owned_slot_claims(
            [slot for slot in managed_slots if slot.managed], live
        ).items()
    }
    consumed_slots: set[int] = set(owned.values())
    by_slot = {slot.slot: slot for slot in managed_slots}
    for reservation in _live_first(reservations, live):
        owned_slot = owned.get(reservation.identity_key)
        slot = (
            by_slot[owned_slot]
            if owned_slot is not None
            else matched_code_slot(
                reservation,
                [
                    item
                    for item in managed_slots
                    if not _owned_by_other_live(item, reservation, live)
                ],
                consumed_slots,
            )
        )
        if slot is None or slot.actual_code is None:
            continue
        if reservation.identity_key in suppression.identity_keys or (
            slot.slot in suppression.slots and reservation.protected_active
        ):
            _reserve_observed_code(requests, entry_id, lockname, reservation, slot)
            continue
        if reservation.code_rotation_pending:
            _LOGGER.info(
                "Skipping adoption in slot %d because its date-based "
                "code must rotate for the updated booking window",
                slot.slot,
            )
            _reserve_observed_code(requests, entry_id, lockname, reservation, slot)
            continue
        if not slot.actual_code.isdecimal() or len(slot.actual_code) != code_length:
            _LOGGER.warning(
                "Skipping adoption in slot %d because the observed code "
                "does not match the configured code length",
                slot.slot,
            )
            _reserve_observed_code(requests, entry_id, lockname, reservation, slot)
            continue
        requests.append(
            AdoptionRequest(
                entry_id=entry_id,
                identity_key=reservation.identity_key,
                code=slot.actual_code,
                code_length=code_length,
                lockname=lockname,
                slot=slot.slot,
                fingerprint_history=frozenset(reservation.fingerprint_history),
            )
        )
    return requests


def _live_first(reservations: list[Reservation], live: set[str]) -> list[Reservation]:
    """Order live stays first so an ended stay cannot claim a successor's slot."""
    return sorted(reservations, key=lambda item: item.identity_key not in live)


def _owned_by_other_live(
    slot: ManagedSlot, reservation: Reservation, live: set[str]
) -> bool:
    """Return whether another live stay owns the code a name match found.

    Adopting it would give one PIN two live owners, so the slot is left
    for its owner instead.
    """
    owners = slot.code_owner_keys & live
    return bool(owners) and reservation.identity_key not in owners


def _reserve_observed_code(
    requests: reissue.AdoptionRequests,
    entry_id: str,
    lockname: str,
    reservation: Reservation,
    slot: ManagedSlot,
) -> None:
    """Hold a suppressed slot's observed code against re-issue elsewhere.

    A suppressed slot is exempt from adoption, so nothing records the code
    it still holds. Without a reservation the allocator is free to hand
    that same code to another booking, which would program a duplicate
    code onto the lock. Non-decimal codes are skipped because the
    allocator can never produce one, so they cannot collide.
    """
    code = slot.actual_code
    if not code or not code.isdecimal():
        return
    requests.observed_reservations.append(
        AdoptionRequest(
            entry_id=entry_id,
            identity_key=reservation.identity_key,
            code=code,
            code_length=len(code),
            lockname=lockname,
            slot=slot.slot,
        )
    )


def build_allocation_requests(
    entry_id: str,
    lockname: str | None,
    code_length: int,
    managed_slots: list[ManagedSlot],
    reservations: list[Reservation],
) -> list[AllocationRequest]:
    """Return deterministic allocation requests for selected reservations."""
    planned_slots = _planned_slots(lockname, managed_slots, reservations)
    requests: list[AllocationRequest] = []
    for reservation in sorted(reservations, key=lambda item: item.identity_key):
        if reservation.identity_key not in planned_slots:
            continue
        planned_slot = planned_slots.get(reservation.identity_key)
        if lockname is not None and planned_slot is None:
            continue
        preferred = reservation.slot_code
        if preferred is None and not reservation.published_once:
            continue
        requests.append(
            AllocationRequest(
                entry_id=entry_id,
                identity_key=reservation.identity_key,
                preferred_code=preferred or ("0" * code_length),
                code_length=code_length,
                fingerprint_history=frozenset(reservation.fingerprint_history),
                previously_published=reservation.published_once,
                lockname=lockname if planned_slot is not None else None,
                slot=planned_slot,
                preferred_code_known=preferred is not None,
                issued_origin=_ISSUED_ORIGINS.get(reservation.issued_origin or ""),
            )
        )
    return requests


def build_rekey_requests(reservations: list[Reservation]) -> list[tuple[str, str]]:
    """Return historical fingerprint moves for active reservations."""
    requests: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for reservation in sorted(reservations, key=lambda item: item.identity_key):
        if reservation.code_rotation_pending:
            continue
        for historical_key in sorted(reservation.fingerprint_history):
            item = (historical_key, reservation.identity_key)
            if historical_key != reservation.identity_key and item not in seen:
                requests.append(item)
                seen.add(item)
    return requests


def _planned_slots(
    lockname: str | None,
    managed_slots: list[ManagedSlot],
    reservations: list[Reservation],
) -> dict[str, int | None]:
    """Return planned physical slots for lock-backed selected reservations."""
    if lockname is None:
        return {
            reservation.identity_key: None
            for reservation in select_eligible_reservations(
                reservations, include_checked_out=True
            )
        }
    if not managed_slots:
        return {}
    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=managed_slots,
        max_events=len([slot for slot in managed_slots if slot.managed]),
        plan_id=str(uuid.uuid4()),
        generated_at=dt.now(),
    )
    return dict(plan.selected)


def matched_code_slot(
    reservation: Reservation,
    managed_slots: list[ManagedSlot],
    consumed_slots: set[int],
) -> ManagedSlot | None:
    """Return the readable coded slot that physically matches a reservation."""
    for slot in managed_slots:
        if (
            slot.managed
            and slot.persisted_identity_key == reservation.identity_key
            and slot.actual_code
            and slot.status is not SlotStatus.UNKNOWN
            and slot.slot not in consumed_slots
        ):
            consumed_slots.add(slot.slot)
            return slot
    matched = find_observed_slot(
        ObservedSlotQuery(
            managed_slots=managed_slots,
            slot_name=reservation.slot_name,
            display_slot_name=reservation.display_slot_name,
            consumed_slots=consumed_slots,
            desired_start=reservation.buffered_start,
            desired_end=reservation.buffered_end,
            event_prefix="",
        )
    )
    if (
        matched is not None
        and matched.actual_code
        and matched.status is not SlotStatus.UNKNOWN
    ):
        return matched
    return None


__all__ = [
    "active_keys",
    "annotate_code_owners",
    "build_adoption_requests",
    "build_allocation_requests",
    "build_cycle_observation",
    "build_rekey_requests",
    "matched_code_slot",
]
