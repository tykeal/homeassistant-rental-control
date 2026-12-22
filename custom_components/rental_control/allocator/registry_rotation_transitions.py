# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that a protected rotation preserves the physical code in a hold."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .association_references import ledger_allocation_references
from .association_references import ledger_owner_reference
from .registry import is_observed_alias
from .reissue_holds import forced_release_hold_key
from .reissue_holds import is_forced_release_hold

type _Owner = tuple[dict[str, Any], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class FencedRotations:
    """Prior owners eligible for the exact rotation transition rules."""

    replaced_bookings: frozenset[str] = frozenset()
    retained_aliases: frozenset[str] = frozenset()


def fenced_rotations(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    prior_owners: dict[str, _Owner],
    target_owners: dict[str, _Owner],
) -> FencedRotations:
    """Recognize a reissue only when a same-slot hold and replacement are fenced."""
    current_fences = {
        fence["owner_ref"]: fence
        for fence in target_data["pending_fences"]
        if fence["fence_type"] == "allocation"
        and fence["created_transaction_id"] == target_data["transaction_id"]
        and fence["created_generation"] == target_data["generation"]
    }
    holds = [
        (ref, target_owners[ref])
        for ref in current_fences
        if ref not in prior_owners
        and ref in target_owners
        and is_forced_release_hold(target_owners[ref][1]["identity_key"])
    ]
    if not holds:
        return FencedRotations()

    prior_by_identity = {
        (owner["entry_id"], owner["identity_key"]): ref
        for ref, (_, owner) in prior_owners.items()
    }
    prior_fenced = {fence["owner_ref"] for fence in prior_data["pending_fences"]}
    replaced_bookings: set[str] = set()
    retained_aliases: set[str] = set()
    for hold_ref, hold in holds:
        entry_id, lockname, slot = _location(hold[1])
        hold_key = hold[1]["identity_key"]
        identity = hold_key.split(":", 1)[0]
        booking_ref = prior_by_identity.get((entry_id, identity))
        if (
            booking_ref is None
            or booking_ref in target_owners
            or _location(prior_owners[booking_ref][1]) != (entry_id, lockname, slot)
            or lockname is None
            or slot is None
            or hold_key != forced_release_hold_key(identity, entry_id, lockname, slot)
        ):
            continue
        hold_refs = ledger_allocation_references(target_data, entry_id, hold_key)
        new_refs = ledger_allocation_references(target_data, entry_id, identity)
        if (
            hold_refs is None
            or new_refs is None
            or hold_refs[0] != hold_ref
            or new_refs[0] not in target_owners
            or target_owners[new_refs[0]][0] is hold[0]
            or _location(target_owners[new_refs[0]][1]) != (entry_id, lockname, slot)
            or any(
                (fence := current_fences.get(refs[0])) is None
                or fence["allocation_ref"] != refs[1]
                or (fence["rc_entry_id"], fence["original_km_entry_id"], fence["slot"])
                != (entry_id, lockname, slot)
                for refs in (hold_refs, new_refs)
            )
        ):
            continue

        if _same_held_code(target_data, prior_owners[booking_ref], hold_ref, hold):
            replaced_bookings.add(booking_ref)
            continue

        # A manual edit can leave the booking's primary code stale. The
        # observed alias may lack its own fence, but this hold keeps its
        # exact code, slot and provenance protected in the same commit.
        aliases = [
            alias_ref
            for alias_ref, source in prior_owners.items()
            if alias_ref not in target_owners
            and source[1]["lock_observed"] is True
            and is_observed_alias(source[1]["identity_key"])
            and _same_held_code(target_data, source, hold_ref, hold)
        ]
        if len(aliases) == 1:
            replaced_bookings.add(booking_ref)
            if aliases[0] not in prior_fenced:
                retained_aliases.add(aliases[0])

    return FencedRotations(frozenset(replaced_bookings), frozenset(retained_aliases))


def _location(owner: dict[str, Any]) -> tuple[str, str | None, int | None]:
    """Return the owner's exact Rental Control, lock and slot coordinates."""
    return owner["entry_id"], owner["lockname"], owner["slot"]


def _same_held_code(
    data: dict[str, Any], source: _Owner, hold_ref: str, hold: _Owner
) -> bool:
    """Match both the old physical code and its immutable provenance."""
    record, owner = source
    hold_record, hold_owner = hold
    return (
        _location(owner) == _location(hold_owner)
        and ledger_owner_reference(
            data, record, {**owner, "identity_key": hold_owner["identity_key"]}
        )
        == hold_ref
        and all(
            hold_record[key] == record[key]
            for key in ("encoding_salt_source", "code_length", "created_at")
        )
        and all(hold_owner[key] == owner[key] for key in ("origin", "first_seen"))
    )
