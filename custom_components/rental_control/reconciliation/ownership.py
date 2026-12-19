# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Code-ownership and stay-end rules shared by the slot planners.

The shared code registry is the authority on which reservation a
programmed PIN belongs to. A slot name only says which guest a slot
was written for, and back-to-back stays of one guest share that name,
so ownership must be consulted before any name or date heuristic.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Iterable
from datetime import datetime

from .enums import SlotStatus
from .identity import _datetime_as_utc
from .plan_models import ManagedSlot
from .plan_models import Reservation


def stay_ended(reservation: Reservation, now: datetime | None) -> bool:
    """Return whether a stay's buffered lock access has already ended.

    A checked-in guest keeps the slot past the end, so a protected stay
    never counts as ended here.
    """
    return (
        now is not None
        and not reservation.protected_active
        and _datetime_as_utc(reservation.buffered_end) <= _datetime_as_utc(now)
    )


def owned_slot_claims(
    managed_slots: Iterable[ManagedSlot], selected_keys: Collection[str]
) -> dict[int, str]:
    """Return occupied slots whose code is owned by one selected reservation.

    A slot whose code has several selected owners is ambiguous and is
    left to the name and date heuristics.
    """
    claims: dict[int, str] = {}
    seen: dict[str, int] = {}
    ambiguous: set[str] = set()
    for ms in sorted(managed_slots, key=lambda item: item.slot):
        if (
            not ms.managed
            or ms.status is not SlotStatus.OCCUPIED
            or ms.actual_code is None
        ):
            continue
        owners = [key for key in ms.code_owner_keys if key in selected_keys]
        if len(owners) != 1:
            continue
        key = owners[0]
        if key in seen:
            ambiguous.add(key)
            continue
        seen[key] = ms.slot
        claims[ms.slot] = key
    return {slot: key for slot, key in claims.items() if key not in ambiguous}


def owned_by_other_live(
    ms: ManagedSlot, live_keys: Collection[str], candidate_keys: Collection[str]
) -> bool:
    """Return whether a live reservation outside *candidate_keys* owns *ms*."""
    owners = {key for key in ms.code_owner_keys if key in live_keys}
    return bool(owners) and not any(key in candidate_keys for key in owners)


def code_in_other_slot(
    managed_slots: Iterable[ManagedSlot], code: str | None, identity_key: str
) -> bool:
    """Return whether *identity_key*'s own code already sits in a managed slot.

    Programming it into a second slot would duplicate the PIN on the lock.
    A preferred code that merely collides with another owner's slot is
    remapped by the allocator, so it does not block the plan.
    """
    return code is not None and any(
        ms.managed
        and ms.status is not SlotStatus.UNKNOWN
        and ms.actual_code == code
        and identity_key in ms.code_owner_keys
        for ms in managed_slots
    )


__all__ = [
    "code_in_other_slot",
    "owned_by_other_live",
    "owned_slot_claims",
    "stay_ended",
]
