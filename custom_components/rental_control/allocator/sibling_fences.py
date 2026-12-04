# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Find the allocation fence that protects an unfenced owner's slot."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from .association_references import ledger_owner_reference
from .registry_safety_models import validate_pending_fence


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
    ledger = data.get("ledger")
    records = ledger.get("records") if isinstance(ledger, dict) else None
    if not isinstance(records, list):
        return []
    owners: dict[str, dict[str, Any]] = {}
    for record in records:
        for item in record.get("owners", []) if isinstance(record, dict) else []:
            if isinstance(item, dict) and (
                reference := ledger_owner_reference(data, record, item)
            ):
                owners[reference] = item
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


def stored_fence_holders(hass: HomeAssistant, entry_id: str) -> frozenset[str]:
    """Return identities of an entry that hold an allocation fence on disk.

    Without a loaded protected registry no owner is known to hold one.
    """
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    loaded = getattr(store, "loaded_result", None)
    data = getattr(loaded, "data", None)
    ledger = data.get("ledger") if isinstance(data, dict) else None
    records = ledger.get("records") if isinstance(ledger, dict) else None
    if not isinstance(data, dict) or not isinstance(records, list):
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
