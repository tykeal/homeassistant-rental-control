# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Cycle-request tests for registry code ownership and ended stays."""

from __future__ import annotations

from datetime import datetime
from datetime import timezone
from types import SimpleNamespace

from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus

ENTRY = "entry"
LOCK = "lock"


def _res(key: str, name: str, start: datetime, end: datetime) -> Reservation:
    """Return a reservation whose buffered window equals its stay."""
    return Reservation(key, start, end, start, end, key, name, name, None)


def _slot(slot: int, name: str, code: str, persisted: str | None = None) -> ManagedSlot:
    """Return an occupied managed slot."""
    return ManagedSlot(
        slot,
        True,
        SlotStatus.OCCUPIED,
        actual_name=name,
        actual_code=code,
        actual_code_present=True,
        persisted_identity_key=persisted,
    )


ENDED = _res(
    "b1",
    "Guest A",
    datetime(2020, 7, 7, 16, tzinfo=timezone.utc),
    datetime(2020, 7, 10, 11, tzinfo=timezone.utc),
)
NEXT = _res(
    "b2",
    "Guest A",
    datetime(2099, 7, 10, 16, tzinfo=timezone.utc),
    datetime(2099, 7, 13, 11, tzinfo=timezone.utc),
)
OTHER = _res(
    "r",
    "Guest R",
    datetime(2099, 7, 11, 16, tzinfo=timezone.utc),
    datetime(2099, 7, 12, 11, tzinfo=timezone.utc),
)


def _adopted(slots: list[ManagedSlot], reservations: list[Reservation]) -> dict:
    """Return adopted slot per identity."""
    requests = cycle_requests.build_adoption_requests(
        ENTRY, LOCK, 4, slots, reservations
    )
    return {request.identity_key: request.slot for request in requests}


def test_active_keys_drop_ended_stay_on_lock_only() -> None:
    """An ended stay stops being active on a lock but not lockless."""
    assert cycle_requests.active_keys([ENDED, NEXT], LOCK) == {"b2"}
    assert cycle_requests.active_keys([ENDED, NEXT], None) == {"b1", "b2"}


def test_successor_adopts_ended_stays_slot() -> None:
    """A live same-name stay, not the ended one, adopts the programmed code."""
    slot = _slot(19, "Guest A", "1111", persisted="b1")
    slot.code_owner_keys = frozenset({"b1"})

    assert _adopted([slot], [ENDED, NEXT]) == {"b2": 19}


def test_owner_adopts_its_slot_before_stale_store_row() -> None:
    """A stale persisted row cannot adopt another live stay's code."""
    owned = _slot(11, "Guest A", "6666", persisted="r")
    owned.code_owner_keys = frozenset({"b2"})

    assert _adopted([owned], [OTHER, NEXT]) == {"b2": 11}


def test_annotate_code_owners_keeps_lock_observed_issuance_owners() -> None:
    """Only this slot's lock-observed issuance owners are recorded."""

    def owner(key: str, slot: int = 19, observed: bool = True) -> AllocationOwner:
        """Return an owner of the slot's code."""
        return AllocationOwner(
            ENTRY,
            key,
            AllocationOrigin.ADOPTED,
            lockname=LOCK,
            slot=slot,
            lock_observed=observed,
        )

    records = {
        "1111": SimpleNamespace(
            owners=[
                owner("b1"),
                owner("b2"),
                owner("stale", observed=False),
                owner("moved", slot=18),
                owner(f"{ENTRY}:observed:{LOCK}:19:19"),
            ]
        )
    }
    allocator = SimpleNamespace(_registry=SimpleNamespace(records=records))
    slots = [_slot(19, "Guest A", "1111"), _slot(18, "Guest B", "2222")]

    cycle_requests.annotate_code_owners(allocator, ENTRY, LOCK, slots)

    assert slots[0].code_owner_keys == frozenset({"b1", "b2"})
    assert slots[1].code_owner_keys == frozenset()


def test_stale_row_on_foreign_owned_slot_still_finds_own_slot() -> None:
    """A stale row on another live stay's slot does not hide a real match."""
    third = _res(
        "b3",
        "Guest C",
        datetime(2099, 7, 14, 16, tzinfo=timezone.utc),
        datetime(2099, 7, 15, 11, tzinfo=timezone.utc),
    )
    joint = _slot(2, "Guest A", "1111", persisted="r")
    joint.code_owner_keys = frozenset({"b2", "b3"})
    own = _slot(3, "Guest R", "7777")

    assert _adopted([joint, own], [OTHER, NEXT, third]) == {"r": 3, "b2": 2}
