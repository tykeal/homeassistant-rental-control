# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Explain, per managed slot, why a planned write has not reached the lock.

Each slot row gains the last refusal code of its planned SET, access
date update and clear, and a summary of the protected operation fences pending on
the slot. Only fixed codes, booleans and the owner's identity key are
exported; the identity key is tokenized by the diagnostics masker like
every other identity in the download, and is omitted unless it names a
current ledger owner the masker knows. Fence and owner references,
allocation references and codes never appear.
"""

from __future__ import annotations

from typing import Any

from ..allocator.models import ProtectionLoadState
from ..allocator.registry_safety_models import validate_pending_fence
from ..allocator.registry_snapshot_owner_transitions import ledger_owner_references
from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..keymaster_runtime import coordinator_lock_key


def annotate(coordinator: Any, allocator: Any | None, rows: list[dict]) -> None:
    """Add refusal codes and pending fence summaries to each slot row."""
    overrides = getattr(coordinator, "event_overrides", None)
    refusals = getattr(overrides, "_set_refusals", None)
    if not isinstance(refusals, dict):
        refusals = {}
    fences = _fences_by_slot(coordinator, allocator)
    for row in rows:
        slot = row["slot"]
        row["last_set_refusal"] = refusals.get((slot, "set"))
        row["last_update_times_refusal"] = refusals.get((slot, "update_times"))
        row["last_clear_refusal"] = refusals.get((slot, "clear"))
        row["pending_fences"] = None if fences is None else fences.get(slot, [])


def _fences_by_slot(
    coordinator: Any, allocator: Any | None
) -> dict[int, list[dict[str, Any]]] | None:
    """Return this lock's pending fences by slot, or None when unknown."""
    data = _acknowledged_data(coordinator)
    lock_key = coordinator_lock_key(coordinator)
    fences = data.get("pending_fences") if data is not None else None
    if data is None or lock_key is None or not isinstance(fences, list):
        return None
    entry_id = getattr(coordinator, "_entry_id", None)
    mine = []
    for fence in fences:
        if not validate_pending_fence(fence):
            return None
        if fence["original_km_entry_id"] == lock_key:
            mine.append(fence)
    owners = _owner_identities(data, allocator) if mine else {}
    found: dict[int, list[dict[str, Any]]] = {}
    for fence in mine:
        found.setdefault(fence["slot"], []).append(
            {
                "fence_type": fence["fence_type"],
                "own_entry": fence["rc_entry_id"] == entry_id,
                "owner_identity_key": owners.get(
                    (fence["rc_entry_id"], fence["owner_ref"])
                ),
            }
        )
    return found


def _acknowledged_data(coordinator: Any) -> dict[str, Any] | None:
    """Return the current protected snapshot, or None while it is not ready.

    A store that is unauthorized or mid-commit still holds an earlier
    snapshot, whose fences may no longer be current.
    """
    hass = getattr(coordinator, "hass", None)
    domain_data = getattr(hass, "data", {}).get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    store = domain_data.get(PROTECTED_REGISTRY_STORE)
    ready = getattr(store, "operation_snapshot_ready", None)
    if not callable(ready) or not ready():
        return None
    loaded = getattr(store, "loaded_result", None)
    data = getattr(loaded, "data", None)
    if getattr(loaded, "state", None) is not ProtectionLoadState.VALID_V2:
        return None
    return data if isinstance(data, dict) else None


def _owner_identities(
    data: dict[str, Any], allocator: Any | None
) -> dict[tuple[str, str], str]:
    """Map each current ledger owner's opaque reference to its identity key.

    Only identities the in-memory ledger also holds are returned, since
    those are the ones the diagnostics masker tokenizes.
    """
    registry = getattr(allocator, "_registry", None)
    known = {
        (owner.entry_id, owner.identity_key)
        for record in getattr(registry, "records", {}).values()
        for owner in getattr(record, "owners", ())
    }
    try:
        references = ledger_owner_references(data)
    except ValueError:
        return {}
    return {
        (entry_id, reference): identity_key
        for reference, (entry_id, identity_key, _slot) in references.items()
        if (entry_id, identity_key) in known
    }
