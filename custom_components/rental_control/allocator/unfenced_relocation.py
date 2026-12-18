# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Prove an unfenced, unobserved owner may move to a freshly fenced slot.

An adopted owner is bound to the slot its code was first seen in, but it
only receives an allocation fence once Rental Control writes that slot.
When the code has since left the lock, the owner holds nothing a fence
could protect, so its move is proven by the owner never having held any
fence, never being stored as seen on the lock and arriving, with the same
code, at a slot of the same lock fenced in the very same transaction.
The release guard separately requires a fresh, verified observation of
the old slot showing the code absent.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from . import release_guard
from .association_references import ledger_allocation_references
from .models import AllocationOwner
from .models import AllocationRecord
from .models import CycleObservation
from .registry_safety_models import validate_pending_fence


def unfenced_move_identity(
    hass: HomeAssistant, owner: AllocationOwner
) -> tuple[str, int] | None:
    """Return the verified lifecycle an unfenced owner's move binds to.

    None unless the owner is lock-bound, not seen on the lock, stored at
    its current location and holds no fence of any type on disk.
    """
    from ..coordinator_helpers.cycle_requests import verified_observation_identity
    from .models import ProtectionLoadState

    if owner.lock_observed or owner.lockname is None or owner.slot is None:
        return None
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    loaded = getattr(store, "loaded_result", None)
    data = getattr(loaded, "data", None)
    if (
        getattr(loaded, "state", None) is not ProtectionLoadState.VALID_V2
        or not isinstance(data, dict)
        or not isinstance(data.get("pending_fences"), list)
    ):
        return None
    references = ledger_allocation_references(data, owner.entry_id, owner.identity_key)
    if references is None or references[2] != owner.slot:
        return None
    for fence in data["pending_fences"]:
        if not validate_pending_fence(fence) or fence["owner_ref"] == references[0]:
            return None
    identity = verified_observation_identity(hass, owner.entry_id)
    if identity is None or identity[0] != owner.lockname:
        return None
    return identity


def unfenced_move_authorized(
    hass: HomeAssistant,
    move: tuple[AllocationRecord, AllocationOwner, tuple[str, AllocationOwner] | None],
    observations: list[CycleObservation],
    releasing: frozenset[str],
) -> bool:
    """Authorize an unfenced owner's move within its lock on fresh evidence.

    The release guard is bound to the current verified lifecycle in place
    of the allocation fence the owner never had, so it still requires a
    live observation of the old slot that shows the code absent.
    """
    record, owner, new = move
    if (
        new is None
        or new[0] != record.code
        or (new[1].entry_id, new[1].lockname) != (owner.entry_id, owner.lockname)
        or new[1].slot in (None, owner.slot)
    ):
        return False
    identity = unfenced_move_identity(hass, owner)
    if identity is None:
        return False
    required = {(owner.entry_id, owner.identity_key): identity}
    return (
        release_guard.release_guard_reason(
            record,
            [owner],
            observations,
            releasing=releasing,
            required_keymaster_identities=required,
        )
        is None
    )


def unfenced_relocation_is_proven(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    owner_reference: str,
    owner: dict[str, Any],
    target_owners: dict[str, tuple[dict[str, Any], dict[str, Any]]],
    prior_record: dict[str, Any],
) -> bool:
    """Accept an unfenced, unobserved owner's move to a newly fenced slot."""
    lockname = owner.get("lockname")
    slot = owner.get("slot")
    if (
        not isinstance(lockname, str)
        or not isinstance(slot, int)
        or isinstance(slot, bool)
        or owner.get("lock_observed") is not False
    ):
        return False
    prior_fences = prior_data["pending_fences"]
    target_fences = target_data["pending_fences"]
    if any(
        fence["owner_ref"] == owner_reference
        or (
            fence["fence_type"] != "allocation"
            and fence["rc_entry_id"] == owner["entry_id"]
            and fence["slot"] == slot
        )
        for fence in (*prior_fences, *target_fences)
    ):
        return False
    moved = [
        (reference, record, item)
        for reference, (record, item) in target_owners.items()
        if (item["entry_id"], item["identity_key"])
        == (owner["entry_id"], owner["identity_key"])
    ]
    if len(moved) != 1:
        return False
    reference, record, item = moved[0]
    new_slot = item.get("slot")
    if (
        item.get("lockname") != lockname
        or not isinstance(new_slot, int)
        or new_slot == slot
        or item.get("lock_observed") is not False
        or (record.get("encoded_code"), record.get("encoding_salt_value"))
        != (prior_record.get("encoded_code"), prior_record.get("encoding_salt_value"))
    ):
        return False
    return any(
        fence["fence_type"] == "allocation"
        and fence["owner_ref"] == reference
        and fence["rc_entry_id"] == owner["entry_id"]
        and fence["original_km_entry_id"] == lockname
        and fence["slot"] == new_slot
        and fence["created_transaction_id"] == target_data["transaction_id"]
        and fence["created_generation"] == target_data["generation"]
        for fence in target_fences
    )
