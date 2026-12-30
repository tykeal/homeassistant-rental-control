# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""One stale managed slot never withholds codes from anyone else.

Two entries share one lock. The first manages slots 6-10 and its slot 6
still holds a code that matches no current reservation while its clear is
pending. Every other guest of both entries must still receive a code, the
current stay must keep its own, and the stale code must stay reserved so
nobody is issued it before the clear lands.
"""

from __future__ import annotations

from types import MappingProxyType
from types import SimpleNamespace
from typing import Any
from typing import cast

import pytest

from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.coordinator_helpers import code_allocation
from custom_components.rental_control.coordinator_helpers import reissue
from custom_components.rental_control.coordinator_helpers import unreadable_slots
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.fake_hass import fake_config
from tests.unit.test_lockless_registry_recovery import _cycle
from tests.unit.test_lockless_registry_recovery import _fake_hass
from tests.unit.test_lockless_registry_recovery import _lock_data
from tests.unit.test_lockless_registry_recovery import _reservation
from tests.unit.test_lockless_registry_recovery import _slot

_STALE = "4321"
_STAY = "1111"
_ENTRY_A = "entry-a"
_ENTRY_B = "entry-b"
_SLOTS_A = range(6, 11)
_SLOTS_B = range(11, 16)


def _allocator() -> DoorCodeAllocator:
    """Build an allocator for two entries sharing the ``front`` lock."""
    entries = [
        SimpleNamespace(
            entry_id=entry_id,
            disabled_by=None,
            data=MappingProxyType(_lock_data("front", start_slot=start, max_events=5)),
        )
        for entry_id, start in ((_ENTRY_A, 6), (_ENTRY_B, 11))
    ]
    hass = SimpleNamespace(
        data={},
        config=fake_config(),
        config_entries=SimpleNamespace(
            async_entries=lambda _domain=None: entries,
            async_get_entry=lambda entry_id: next(
                (entry for entry in entries if entry.entry_id == entry_id), None
            ),
        ),
    )
    allocator = DoorCodeAllocator(cast(Any, hass))
    allocator._store = SimpleNamespace(async_save=lambda _registry: None)  # type: ignore[assignment]
    return allocator


def _free(slot: int) -> ManagedSlot:
    """Build a readable empty managed slot."""
    return ManagedSlot(slot=slot, managed=True, status=SlotStatus.FREE)


def _stale(slot: int) -> ManagedSlot:
    """Build a blank, disabled slot still holding a code, as in the incident."""
    return ManagedSlot(
        slot=slot,
        managed=True,
        status=SlotStatus.OCCUPIED,
        actual_name="",
        actual_code=_STALE,
        actual_code_present=True,
    )


def _new_guest(identity_key: str) -> Reservation:
    """Build an unissued reservation whose preferred code is the stale one."""
    return _reservation(identity_key, code=_STALE, published=False)


def _masked(slot: int) -> ManagedSlot:
    """Build a slot Keymaster masks while the lock still holds its PIN."""
    return ManagedSlot(slot=slot, managed=True, status=SlotStatus.UNKNOWN)


async def _cycle_a(
    allocator: DoorCodeAllocator,
    reservations: list[Any],
    *,
    stale: bool = True,
    masked: bool = False,
    clearing: bool = True,
) -> None:
    """Cycle the first entry: slot 6 stale unless cleared, a stay in slot 7.

    A masked slot 6 is one whose PIN RC emptied and is still clearing.
    """
    first = _masked(6) if masked else _stale(6) if stale else _free(6)
    slots = [first, _slot(7, _STAY), *(_free(slot) for slot in _SLOTS_A[2:])]
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(code_allocation, "get_allocator", lambda _hass: allocator)
        await code_allocation.async_resolve_codes(
            reissue.CodeResolutionRequest(
                hass=cast(Any, _fake_hass()),
                entry_id=_ENTRY_A,
                lockname="front",
                code_length=4,
                managed_slots=slots,
                reservations=reservations,
                pending_clear_slots=frozenset({6})
                if masked and clearing
                else frozenset(),
            )
        )


async def _cycle_b(allocator: DoorCodeAllocator, reservations: list[Any]) -> None:
    """Cycle the sibling entry, whose slots are all free."""
    await _cycle(
        allocator,
        reservations,
        entry_id=_ENTRY_B,
        lockname="front",
        managed_slots=[_free(slot) for slot in _SLOTS_B],
    )


async def test_stale_slot_withholds_no_codes_and_stays_reserved() -> None:
    """Both entries issue codes while the stale code stays reserved."""
    allocator = _allocator()
    stay = _reservation("identity-stay", code=_STAY)
    guest_a = _new_guest("identity-guest-a")
    early_b = _new_guest("identity-guest-b")

    await _cycle_b(allocator, [early_b])
    assert early_b.slot_code is None, "an unread lock may hold any code"

    await _cycle_a(allocator, [stay, guest_a])
    guest_b = _new_guest("identity-guest-b")
    await _cycle_b(allocator, [guest_b])

    assert allocator._pending_adoption == set()
    assert stay.slot_code == _STAY
    assert guest_a.slot_code not in (None, _STALE, _STAY)
    assert guest_b.slot_code not in (None, _STALE, _STAY, guest_a.slot_code)


async def test_stale_code_is_released_once_its_clear_lands() -> None:
    """A later read without the stale code stops reserving it."""
    allocator = _allocator()
    stay = _reservation("identity-stay", code=_STAY)
    await _cycle_b(allocator, [])
    await _cycle_a(allocator, [stay])

    guest = _new_guest("identity-guest")
    await _cycle_a(allocator, [stay, guest], stale=False)

    assert stay.slot_code == _STAY
    assert guest.slot_code == _STALE


async def test_stale_slot_masked_after_its_clear_withholds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale slot Keymaster masks while the lock deletes it blocks nobody.

    After the direct PIN clear, Keymaster reports the empty PIN as masked
    until the lock confirms the delete. The code it last showed is still
    known, so it stays reserved without shutting either entry's gate or
    being reported as unreadable.
    """
    reported: list[list[int]] = []
    monkeypatch.setattr(
        unreadable_slots,
        "report_unreadable_slots",
        lambda _hass, _entry, _lock, slots: reported.append(slots),
    )
    allocator = _allocator()
    stay = _reservation("identity-stay", code=_STAY)
    await _cycle_b(allocator, [])
    await _cycle_a(allocator, [stay])

    guest_a = _new_guest("identity-guest-a")
    await _cycle_a(allocator, [stay, guest_a], masked=True)
    guest_b = _new_guest("identity-guest-b")
    await _cycle_b(allocator, [guest_b])

    assert stay.slot_code == _STAY
    assert guest_a.slot_code not in (None, _STALE, _STAY)
    assert guest_b.slot_code not in (None, _STALE, _STAY, guest_a.slot_code)
    assert all(slots == [] for slots in reported)


async def test_unreadable_slot_rc_is_not_clearing_still_blocks() -> None:
    """Only a slot RC is clearing may carry its last-read code.

    Any other slot that turns unreadable may now hold a code nobody has
    seen, so it keeps blocking until it reads again, however many cycles
    pass.
    """
    allocator = _allocator()
    stay = _reservation("identity-stay", code=_STAY)
    await _cycle_b(allocator, [])
    await _cycle_a(allocator, [stay])

    guest = _new_guest("identity-guest")
    for _ in range(2):
        await _cycle_a(allocator, [stay, guest], masked=True, clearing=False)

    assert stay.slot_code == _STAY
    assert guest.slot_code is None
