# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Registry code-ownership matching phases for the desired-slot planner."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .enums import SlotStatus
from .ownership import owned_by_other_live
from .ownership import owned_slot_claims
from .plan_models import ManagedSlot
from .plan_models import Reservation

if TYPE_CHECKING:
    from .desired import DesiredPlanState


def match_code_owned_slots(state: DesiredPlanState) -> None:
    """Match occupied slots to the selected reservation owning their code.

    Registry ownership outranks every name, persisted-identity and date
    heuristic, so a slot programmed with one live guest's code is never
    handed to another guest that merely shares the slot name.
    """
    claims = owned_slot_claims(
        (
            ms
            for ms in state.managed_by_slot.values()
            if ms.slot not in state.matched_slots
        ),
        {
            res.identity_key
            for res in state.selected
            if res.identity_key not in state.matched_reservations
        },
    )
    for slot, identity_key in claims.items():
        state.matched_slots[slot] = identity_key
        state.matched_reservations.add(identity_key)
        state.plan.diagnostics.setdefault("code_owner_matches", {})[slot] = {
            "identity_key": identity_key
        }


def owner_safe_pairs(
    state: DesiredPlanState,
    pairs: list[tuple[ManagedSlot, Reservation]],
    unpaired: list[Reservation],
) -> list[tuple[ManagedSlot, Reservation]]:
    """Return *pairs* with each owned slot paired only to one of its owners.

    A slot whose code a live stay owns goes to an unpaired owner from the
    same group, or stays unmatched, so a non-owner falls back to a free slot.
    """
    kept = {
        res.identity_key
        for ms, res in pairs
        if not owned_by_other_live(ms, state.live_keys, {res.identity_key})
    }
    spare: list[Reservation] = []
    for res in [*unpaired, *(res for _ms, res in pairs)]:
        if res.identity_key not in kept:
            kept.add(res.identity_key)
            spare.append(res)
    safe: list[tuple[ManagedSlot, Reservation]] = []
    for ms, res in pairs:
        if not owned_by_other_live(ms, state.live_keys, {res.identity_key}):
            safe.append((ms, res))
            continue
        owner = next(
            (item for item in spare if item.identity_key in ms.code_owner_keys), None
        )
        if owner is not None:
            spare.remove(owner)
            safe.append((ms, owner))
    return safe


def match_jointly_owned_slots(state: DesiredPlanState) -> None:
    """Give each still-unmatched owned slot to an owner whose code it holds.

    A code with several live owners is never planned into a second slot,
    so one of those owners keeps the slot instead of all overflowing.
    """
    for ms in sorted(state.managed_by_slot.values(), key=lambda item: item.slot):
        if ms.slot in state.matched_slots or ms.status is not SlotStatus.OCCUPIED:
            continue
        owner = next(
            (
                res
                for res in state.selected
                if res.identity_key in ms.code_owner_keys
                and res.identity_key not in state.matched_reservations
                and res.slot_code == ms.actual_code
            ),
            None,
        )
        if owner is not None:
            state.matched_slots[ms.slot] = owner.identity_key
            state.matched_reservations.add(owner.identity_key)
            state.plan.diagnostics.setdefault("code_owner_matches", {})[ms.slot] = {
                "identity_key": owner.identity_key
            }


__all__ = [
    "match_code_owned_slots",
    "match_jointly_owned_slots",
    "owner_safe_pairs",
]
