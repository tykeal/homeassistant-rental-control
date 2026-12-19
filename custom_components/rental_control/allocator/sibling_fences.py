# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Find the fence or confirmed clear that protects an unfenced owner's slot."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from .association_references import ledger_owner_reference
from .models import AllocationOwner
from .registry_safety_models import validate_pending_fence
from .registry_safety_models import validate_resolution_tombstone


def release_evidence(
    data: dict[str, Any], entry_id: str, owner_reference: str, slot: int | None
) -> list[dict[str, Any]]:
    """Return the owner's own allocation fences, else its slot's stand-in."""
    fences = [
        fence
        for fence in data.get("pending_fences", [])
        if validate_pending_fence(fence)
        and fence["fence_type"] == "allocation"
        and fence["rc_entry_id"] == entry_id
        and fence["owner_ref"] == owner_reference
        and fence["slot"] == slot
    ]
    return (
        fences
        or shadowing_slot_fences(data, owner_reference)
        or cleared_slot_tombstones(data, owner_reference)
    )


def shadowing_slot_fences(
    data: dict[str, Any], owner_reference: str
) -> list[dict[str, Any]]:
    """Return the fences of the same-slot owner standing for an unfenced one.

    A slot holds one allocation fence, so a second owner of the same entry,
    lock and slot never receives its own. The stored registry proves such
    an owner's release from its sibling's fence only once the owner is
    stored as no longer seen on the lock, so nothing is returned otherwise
    or when the owner holds any fence itself.
    """
    owners = _owners_by_reference(data)
    owner = owners.get(owner_reference)
    if owner is None or owner.get("lock_observed") is not False:
        return []
    location = (owner.get("entry_id"), owner.get("lockname"), owner.get("slot"))
    fences = [
        fence
        for fence in data.get("pending_fences", [])
        if validate_pending_fence(fence) and fence["fence_type"] == "allocation"
    ]
    if any(fence["owner_ref"] == owner_reference for fence in fences):
        return []
    return [
        fence
        for fence in fences
        if (fence["rc_entry_id"], fence["slot"]) == (location[0], location[2])
        and (sibling := owners.get(fence["owner_ref"])) is not None
        and (sibling.get("entry_id"), sibling.get("lockname"), sibling.get("slot"))
        == location
    ]


def cleared_slot_tombstones(
    data: dict[str, Any], owner_reference: str, *, require_unseen: bool = True
) -> list[dict[str, Any]]:
    """Return the confirmed clear of the slot an unfenced owner stands for.

    A managed slot whose code only stale owners stand for is cleared under
    one of them as the pending-clear carrier (see
    ``keymaster_stale_clear``). The confirmed clear's tombstone then binds
    every unfenced owner still stored at that entry, lock and slot to the
    clearing Keymaster lifecycle, as a sibling's allocation fence does,
    for as long as the carrier itself is still stored, wherever it has
    since moved. An owner whose own allocation fence still stands for the
    slot, such as the carrier set there, qualifies as well, while an owner
    with any other fence in flight does not. Unless ``require_unseen`` is
    false, it qualifies only once it is stored as no longer seen.
    """
    owners = _owners_by_reference(data)
    owner = owners.get(owner_reference)
    if owner is None or (require_unseen and owner.get("lock_observed") is not False):
        return []
    location = (owner.get("entry_id"), owner.get("lockname"), owner.get("slot"))
    if not isinstance(location[1], str) or not isinstance(location[2], int):
        return []
    if any(
        validate_pending_fence(fence)
        and fence["owner_ref"] == owner_reference
        and fence["fence_type"] != "allocation"
        for fence in data.get("pending_fences", [])
    ):
        return []
    return [
        tombstone
        for tombstone in data.get("tombstones", [])
        if validate_resolution_tombstone(tombstone)
        and tombstone["fence_type"] == "pending_clear"
        and tombstone["resolution_kind"] == "clear_confirmed"
        and (
            tombstone["rc_entry_id"],
            tombstone["original_km_entry_id"],
            tombstone["slot"],
        )
        == location
        and tombstone["owner_ref"] in _carriers_at(data, location)
    ][-1:]


def stored_cleared_owners(hass: HomeAssistant, entry_id: str) -> frozenset[str]:
    """Return identities of an entry whose slot a stored clear stands for."""
    data = _stored_data(hass)
    if data is None:
        return frozenset()
    return frozenset(
        item["identity_key"]
        for reference, item in _owners_by_reference(data).items()
        if item.get("entry_id") == entry_id
        and cleared_slot_tombstones(data, reference, require_unseen=False)
    )


def all_cleared(hass: HomeAssistant, owners: list[AllocationOwner]) -> bool:
    """Return whether every owner is stored unseen at a slot cleared for it."""
    return bool(owners) and all(
        owner.lock_observed is False
        and owner.identity_key in stored_cleared_owners(hass, owner.entry_id)
        for owner in owners
    )


def stored_clear_carriers(
    hass: HomeAssistant, entry_id: str
) -> dict[str, frozenset[tuple[str, int]]]:
    """Return an entry's stored clear carriers and the slots they cleared.

    A carrier's clear proves the release of every unfenced owner still at
    the cleared slot, so the sweep holds it back like a fence holder, even
    once it has moved, until they go.
    """
    data = _stored_data(hass)
    carriers: dict[str, set[tuple[str, int]]] = {}
    for tombstone in data.get("tombstones", []) if data is not None else []:
        if not (
            validate_resolution_tombstone(tombstone)
            and tombstone["fence_type"] == "pending_clear"
            and tombstone["resolution_kind"] == "clear_confirmed"
            and tombstone["rc_entry_id"] == entry_id
        ):
            continue
        slot = (tombstone["original_km_entry_id"], tombstone["slot"])
        identity = _carriers_at(data, (entry_id, *slot)).get(tombstone["owner_ref"])
        if identity is not None:
            carriers.setdefault(identity, set()).add(slot)
    return {identity: frozenset(slots) for identity, slots in carriers.items()}


def stored_fence_holders(hass: HomeAssistant, entry_id: str) -> frozenset[str]:
    """Return identities of an entry that hold an allocation fence on disk.

    Without a loaded protected registry no owner is known to hold one.
    """
    data = _stored_data(hass)
    ledger = data.get("ledger") if data is not None else None
    records = ledger.get("records") if isinstance(ledger, dict) else None
    if data is None or not isinstance(records, list):
        return frozenset()
    fenced = {
        fence["owner_ref"]
        for fence in data.get("pending_fences", [])
        if validate_pending_fence(fence)
        and fence["fence_type"] == "allocation"
        and fence["rc_entry_id"] == entry_id
    }
    return frozenset(
        item["identity_key"]
        for record in records
        if isinstance(record, dict)
        for item in record.get("owners", [])
        if isinstance(item, dict)
        and item.get("entry_id") == entry_id
        and ledger_owner_reference(data, record, item) in fenced
    )


def _stored_data(hass: HomeAssistant) -> dict[str, Any] | None:
    """Return the loaded protected registry snapshot, if any."""
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    data = getattr(getattr(store, "loaded_result", None), "data", None)
    return data if isinstance(data, dict) else None


def _carriers_at(data: Any, location: tuple[Any, Any, Any]) -> dict[str, str]:
    """Map the reference each stored owner would have at ``location``.

    An owner reference names its slot, so a carrier that has moved since
    its clear is found under the reference it had at the cleared slot.
    """
    ledger = data.get("ledger")
    records = ledger.get("records") if isinstance(ledger, dict) else None
    carriers: dict[str, str] = {}
    for record in records if isinstance(records, list) else []:
        for item in record.get("owners", []) if isinstance(record, dict) else []:
            if not isinstance(item, dict) or item.get("entry_id") != location[0]:
                continue
            placed = {**item, "lockname": location[1], "slot": location[2]}
            if reference := ledger_owner_reference(data, record, placed):
                carriers[reference] = item["identity_key"]
    return carriers


def _owners_by_reference(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index serialized ledger owners by their opaque location reference."""
    ledger = data.get("ledger")
    records = ledger.get("records") if isinstance(ledger, dict) else None
    owners: dict[str, dict[str, Any]] = {}
    for record in records if isinstance(records, list) else []:
        for item in record.get("owners", []) if isinstance(record, dict) else []:
            if isinstance(item, dict) and (
                reference := ledger_owner_reference(data, record, item)
            ):
                owners[reference] = item
    return owners
