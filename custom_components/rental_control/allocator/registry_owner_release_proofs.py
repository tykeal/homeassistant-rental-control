# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Prove a prior ledger owner may leave its protected location."""

from __future__ import annotations

from typing import Any

from .association_references import ledger_owner_reference
from .registry import _is_physical_only
from .sibling_fences import cleared_slot_tombstones
from .unfenced_relocation import unfenced_relocation_is_proven


def serialized_owners(
    data: dict[str, Any],
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Index serialized owners by their salted allocation/location reference."""
    ledger = data.get("ledger")
    if not isinstance(ledger, dict) or not isinstance(ledger.get("records"), list):
        return {}
    owners: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for record in ledger["records"]:
        if not isinstance(record, dict) or not isinstance(record.get("owners"), list):
            return {}
        for owner in record["owners"]:
            if not isinstance(owner, dict):
                return {}
            reference = ledger_owner_reference(data, record, owner)
            if reference is None or reference in owners:
                return {}
            owners[reference] = (record, owner)
    return owners


def release_is_proven(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    reference: str,
    prior: tuple[dict[str, Any], dict[str, Any]],
    target_owners: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> bool:
    """Accept a fenced, shadowed or cleared release, or an unfenced move."""
    record, owner = prior
    return (
        _owner_release_is_proven(prior_data, target_data, reference, owner)
        or unfenced_shadowed_release_is_proven(
            prior_data, target_data, reference, owner
        )
        or cleared_slot_release_is_proven(prior_data, target_data, reference)
        or booking_shadowed_release_is_proven(
            prior_data, target_data, reference, owner, target_owners
        )
        or unfenced_relocation_is_proven(
            prior_data, target_data, reference, owner, target_owners, record
        )
    )


def _owner_release_is_proven(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    owner_reference: str,
    owner: dict[str, Any],
) -> bool:
    """Require exact physical proof unless the owner has no lock or slot."""
    if owner.get("lockname") is None and owner.get("slot") is None:
        # A lockless reservation never addresses a Keymaster slot, so there is
        # no physical allocation fence to resolve before releasing its owner.
        return True
    prior_fences = {
        fence["fence_id"]: fence
        for fence in prior_data["pending_fences"]
        if fence["fence_type"] == "allocation"
        and fence["owner_ref"] == owner_reference
        and fence["rc_entry_id"] == owner["entry_id"]
        and fence["slot"] == owner["slot"]
    }
    target_tombstones = {
        tombstone["fence_id"]: tombstone
        for tombstone in target_data["tombstones"]
        if tombstone["resolution_kind"] == "owner_released"
    }
    transaction_id = target_data["transaction_id"]
    generation = target_data["generation"]
    return any(
        fence_id in target_tombstones
        and target_tombstones[fence_id]["resolved_transaction_id"] == transaction_id
        and target_tombstones[fence_id]["resolved_generation"] == generation
        for fence_id in prior_fences
    )


def unfenced_shadowed_release_is_proven(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    owner_reference: str,
    owner: dict[str, Any],
) -> bool:
    """Accept dropping an unfenced, unobserved owner from a still-fenced slot.

    A slot holds one allocation fence at a time, so a second owner adopted
    at the same entry, lock and slot never receives one and could never be
    released with tombstone proof. Its release is physically safe only
    when it was not seen on the lock, it never held any fence, and the
    fence that actually protects the slot either survives unchanged in the
    target together with its owner at the very same location or is
    resolved by that owner's proven release in the same transaction.
    """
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
        for fence in (*prior_fences, *target_fences)
    ):
        return False
    prior_owners = serialized_owners(prior_data)
    target_owners = serialized_owners(target_data)
    for fence in prior_fences:
        if (
            fence["fence_type"] != "allocation"
            or fence["rc_entry_id"] != owner["entry_id"]
            or fence["slot"] != slot
        ):
            continue
        prior_sibling = prior_owners.get(fence["owner_ref"])
        if fence in target_fences:
            sibling = target_owners.get(fence["owner_ref"])
        elif prior_sibling is not None and _owner_release_is_proven(
            prior_data, target_data, fence["owner_ref"], prior_sibling[1]
        ):
            # The slot's fenced owner is provably released in this transaction.
            sibling = prior_sibling
        else:
            continue
        if sibling is not None and (
            sibling[1]["entry_id"],
            sibling[1].get("lockname"),
            sibling[1].get("slot"),
        ) == (owner["entry_id"], lockname, slot):
            return True
    return False


def cleared_slot_release_is_proven(
    prior_data: dict[str, Any], target_data: dict[str, Any], owner_reference: str
) -> bool:
    """Accept dropping an unfenced, unobserved owner from a cleared slot.

    The stored snapshot must already show the owner as no longer seen, with
    no fence of its own, and retain the confirmed clear of its exact entry,
    lock and slot taken by an owner still stored, wherever it has since
    moved; the owner may take no fence in the target either.
    """
    return bool(cleared_slot_tombstones(prior_data, owner_reference)) and not any(
        fence["owner_ref"] == owner_reference for fence in target_data["pending_fences"]
    )


def booking_shadowed_release_is_proven(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    owner_reference: str,
    owner: dict[str, Any],
    target_owners: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> bool:
    """Accept dropping an unfenced booking another booking on its slot keeps.

    When a repeat guest's booking adopted the code an earlier booking
    left on the same slot, both stand for one physical presence and the
    allocator releases the stale one as shadowed (#942). Neither may hold
    a fence when both were adopted unfenced, so the proof is that the
    target keeps, unchanged from the prior ledger, the very same code
    issued to another booking of the same entry, lock and slot: the slot
    stays reserved and nothing on the lock changes. A booking the same
    transaction introduces, such as a rekey's new identity, never proves
    its predecessor's release. Observed aliases and forced-release holds
    never qualify.
    """
    identity = owner.get("identity_key")
    if (
        not isinstance(identity, str)
        or _is_physical_only(identity)
        or not isinstance(owner.get("lockname"), str)
        or not isinstance(owner.get("slot"), int)
        or any(
            fence["owner_ref"] == owner_reference
            for fence in (*prior_data["pending_fences"], *target_data["pending_fences"])
        )
    ):
        return False
    location = (owner["entry_id"], owner["lockname"], owner["slot"])
    prior_owners = serialized_owners(prior_data)
    return any(
        isinstance(other.get("identity_key"), str)
        and other["identity_key"] != identity
        and not _is_physical_only(other["identity_key"])
        and (other.get("entry_id"), other.get("lockname"), other.get("slot"))
        == location
        and ledger_owner_reference(
            target_data, record, {**other, "identity_key": identity}
        )
        == owner_reference
        and reference in prior_owners
        for reference, (record, other) in target_owners.items()
    )
