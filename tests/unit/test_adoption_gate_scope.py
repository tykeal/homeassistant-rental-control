# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Scope of the adoption gate across entries (#846).

Every entry shares one door code space, so a lock whose codes are not
known yet must withhold issuance from every entry. A lock whose every
slot has been read is different: its codes are known, so it withholds
nothing, and no entry may receive one of the codes read from it that
the registry does not hold. A code matching no reservation never holds
adoption open (#1050); the plan clears it.
"""

from __future__ import annotations

import logging
from types import MappingProxyType
from types import SimpleNamespace
from typing import Any
from typing import cast

import pytest

from custom_components.rental_control.allocator import lock_holds
from custom_components.rental_control.allocator.adoption_barriers import (
    hold_for_adoption,
)
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.allocator_protocol import AllocatorState
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import ObservedLock
from custom_components.rental_control.allocator.models import ProtectionLoadResult
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.models import ReissuePreviewRequest
from custom_components.rental_control.allocator.recovery import (
    ADOPTION_GATE_WARNING_SECONDS,
)
from custom_components.rental_control.allocator.recovery import gate_entries
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers import slot_exclusions
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.fake_hass import fake_config
from tests.unit.test_lockless_registry_recovery import _CODE
from tests.unit.test_lockless_registry_recovery import _allocator
from tests.unit.test_lockless_registry_recovery import _cycle
from tests.unit.test_lockless_registry_recovery import _lock_data
from tests.unit.test_lockless_registry_recovery import _reservation
from tests.unit.test_lockless_registry_recovery import _slot

_UNMATCHED = "1234"


async def _read_unmatched_lock(
    allocator: DoorCodeAllocator, *, unreadable: bool = False, pending: bool = True
) -> None:
    """Cycle the lock entry with a code that matches no reservation.

    ``pending`` keeps the entry awaiting adoption through the read, as an
    unmet readoption barrier on the lock it moved from does.
    """
    if pending:
        hold_for_adoption(allocator, "entry-lock", "old-front")
    slots = [_slot(1, _UNMATCHED)]
    if unreadable:
        slots.append(ManagedSlot(slot=2, managed=True, status=SlotStatus.UNKNOWN))
    await _cycle(
        allocator, [], entry_id="entry-lock", lockname="front", managed_slots=slots
    )


async def test_unmatched_code_completes_adoption_and_blocks_nobody() -> None:
    """A stale code matching no reservation withholds no entry's codes."""
    allocator = _allocator("entry-lock")
    await _read_unmatched_lock(allocator, pending=False)

    assert allocator._pending_adoption == set()
    assert allocator._adopted_locks["entry-lock"].lockname == "front"

    reservations = [_reservation(code=_UNMATCHED, published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code not in (None, _UNMATCHED)


async def test_read_pending_lock_does_not_block_other_entries() -> None:
    """A pending lock read in full withholds no other entry's codes."""
    allocator = _allocator("entry-lock")
    await _read_unmatched_lock(allocator)

    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert allocator._pending_adoption == {"entry-lock"}
    assert reservations[0].slot_code == _CODE
    assert allocator.diagnostics["pending_adoption_read"] == ["entry-lock"]


async def test_code_read_from_pending_lock_is_never_issued() -> None:
    """Another entry never receives a code sitting in a pending lock."""
    allocator = _allocator("entry-lock")
    await _read_unmatched_lock(allocator)

    reservations = [_reservation(code=_UNMATCHED, published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code not in (None, _UNMATCHED)
    preview = await allocator.async_preview_reissue(
        ReissuePreviewRequest(
            entry_id="entry-free",
            identity_key="identity-b",
            preferred_code=_UNMATCHED,
            code_length=4,
            lockname=None,
            slot=None,
        )
    )
    assert preview.reason != "adoption_pending"
    assert preview.replacement_code not in (None, _UNMATCHED)


async def test_unread_pending_lock_blocks_every_entry() -> None:
    """A lock not yet read, or with an unread slot, may hold any code."""
    allocator = _allocator("entry-lock")

    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")
    assert reservations[0].slot_code is None

    await _read_unmatched_lock(allocator, unreadable=True)
    await _cycle(allocator, reservations, entry_id="entry-free")
    assert reservations[0].slot_code is None


async def test_reloading_the_entry_forgets_its_read_lock() -> None:
    """A re-registered entry must read its lock again before others issue."""
    allocator = _allocator("entry-lock")
    await _read_unmatched_lock(allocator)
    await allocator.async_register_entry("entry-lock")

    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code is None


@pytest.mark.parametrize(
    ("lock", "max_events"), [("back", 1), ("front", 2)], ids=["moved", "widened"]
)
async def test_options_change_makes_the_read_lock_unread(
    lock: str, max_events: int
) -> None:
    """A lock or range changed in place must be read again (#856)."""
    allocator = _allocator("entry-lock")
    await _read_unmatched_lock(allocator)
    entry = allocator.hass.config_entries.async_get_entry("entry-lock")
    assert entry is not None
    entry.data = MappingProxyType(_lock_data(lock, max_events=max_events))

    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code is None
    assert allocator.diagnostics["pending_adoption_read"] == []


async def test_removed_exclusion_makes_the_read_lock_unread() -> None:
    """Clearing an exclusion makes its unreadable slot count again."""
    allocator = _allocator("entry-lock")
    entry = allocator.hass.config_entries.async_get_entry("entry-lock")
    assert entry is not None
    data = _lock_data("front", max_events=2)
    entry.data = MappingProxyType(
        {**data, CONF_EXCLUDED_SLOTS: [{"slot": 2, "reason": None}]}
    )
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(
            slot_exclusions, "revalidate_persisted", lambda *_args: {2: None}
        )
        await _read_unmatched_lock(allocator, unreadable=True)
    assert allocator.diagnostics["pending_adoption_read"] == ["entry-lock"]

    entry.data = MappingProxyType(data)
    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code is None
    assert allocator.diagnostics["pending_adoption_read"] == []


async def test_lost_registry_keeps_the_gate_global() -> None:
    """Registry-loss recovery still waits for every pending entry."""
    allocator = _allocator("entry-lock")
    allocator._registry_lost = True
    allocator._registry_missing = True
    await _read_unmatched_lock(allocator)

    reservations = [_reservation(published=False)]
    await _cycle(allocator, reservations, entry_id="entry-free")

    assert reservations[0].slot_code is None


def test_lockless_entry_with_a_leftover_copy_is_not_gated() -> None:
    """A lockless entry's stale lock name never makes it wait for a lock."""

    def entry(entry_id: str, mode: AssociationMode, km: str | None) -> object:
        """Build a config entry carrying the Front Door copy."""
        tuple_ = AssociationTuple(True, "Front Door", km, 1, "a" * 32, mode)
        return SimpleNamespace(
            entry_id=entry_id,
            disabled_by=None,
            data=tuple_.merge_into_config({}),
        )

    entries = [
        entry("lockless", AssociationMode.EXPLICIT_LOCKLESS, None),
        entry("linked", AssociationMode.VERIFIED, "km-front"),
    ]
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda _domain: entries)
    )

    assert gate_entries(hass, include_disabled=True) == {"linked"}


_SIBLING_CODE = "4321"


def _shared_lock_allocator(
    *, sibling_linked: bool = False, sibling_disabled: bool = False
) -> DoorCodeAllocator:
    """Build an allocator for two entries driving slots of one Front lock.

    ``entry-x`` is linked to the Keymaster entry ``km-front``.  The
    sibling ``entry-y`` either is linked too or is an upgraded entry
    whose link Repair is still pending, which tracks the same lock by
    the slug of its stored lock name instead.
    """
    linked = AssociationTuple(
        True, "Front", "km-front", 1, "a" * 32, AssociationMode.VERIFIED
    )
    x_data = linked.merge_into_config(_lock_data("front", start_slot=1))
    y_data = (
        linked.merge_into_config(_lock_data("front", start_slot=2))
        if sibling_linked
        else _lock_data("Front", start_slot=2)
    )
    entries = [
        SimpleNamespace(
            entry_id="km-front",
            domain="keymaster",
            title="Front",
            disabled_by=None,
            data=MappingProxyType({"lockname": "Front"}),
        ),
        SimpleNamespace(
            entry_id="entry-x",
            domain=DOMAIN,
            title="Unit X",
            disabled_by=None,
            data=MappingProxyType(x_data),
        ),
        SimpleNamespace(
            entry_id="entry-y",
            domain=DOMAIN,
            title="Unit Y",
            disabled_by="user" if sibling_disabled else None,
            data=MappingProxyType(y_data),
        ),
    ]
    hass = SimpleNamespace(
        data={},
        config=fake_config(),
        config_entries=SimpleNamespace(
            async_entries=lambda domain=None: [
                entry for entry in entries if domain in (None, entry.domain)
            ],
            async_get_entry=lambda entry_id: next(
                (entry for entry in entries if entry.entry_id == entry_id), None
            ),
        ),
    )
    allocator = DoorCodeAllocator(cast(Any, hass))
    allocator._store = cast(Any, SimpleNamespace(async_save=lambda _registry: None))
    return allocator


async def _cycle_x(allocator: DoorCodeAllocator) -> Reservation:
    """Run entry-x's cycle for a new booking preferring the sibling's code."""
    reservation = _reservation(code=_SIBLING_CODE, published=False)
    await _cycle(
        allocator,
        [reservation],
        entry_id="entry-x",
        lockname="km-front",
        managed_slots=[ManagedSlot(slot=1, managed=True, status=SlotStatus.FREE)],
    )
    return reservation


async def _cycle_y(allocator: DoorCodeAllocator, lockname: str) -> None:
    """Run entry-y's cycle, reading the sibling code its slot holds."""
    await _cycle(
        allocator,
        [_reservation(identity_key="identity-y", code=_SIBLING_CODE)],
        entry_id="entry-y",
        lockname=lockname,
        managed_slots=[_slot(2, _SIBLING_CODE)],
    )


@pytest.mark.parametrize(
    ("sibling_linked", "lost"),
    [(False, False), (True, False), (False, True)],
    ids=["repair-pending", "linked", "registry-lost"],
)
async def test_failed_sibling_setup_withholds_codes_on_its_lock(
    sibling_linked: bool, lost: bool
) -> None:
    """A sibling that never read its slots holds new codes on the lock.

    Setup failure, including a deferred setup that Home Assistant will
    retry, unregisters the entry from the adoption gate before it has
    read its slots, so the codes already programmed there are known to
    nobody. Another entry on the same lock must not issue until the
    sibling reads them; once it has, the code it holds is never issued.
    """
    allocator = _shared_lock_allocator(sibling_linked=sibling_linked)
    allocator._registry_lost = lost
    allocator._registry_missing = lost
    await allocator.async_unregister_entry("entry-y")

    reservation = await _cycle_x(allocator)

    assert "entry-y" not in allocator._pending_adoption
    assert reservation.slot_code is None

    await allocator.async_register_entry("entry-y")
    await _cycle_y(allocator, "km-front" if sibling_linked else "front")
    reservation = await _cycle_x(allocator)

    assert reservation.slot_code not in (None, _SIBLING_CODE)


async def test_disabled_sibling_does_not_hold_codes() -> None:
    """A disabled sibling runs no cycle, so it must not hold the lock."""
    allocator = _shared_lock_allocator(sibling_disabled=True)

    reservation = await _cycle_x(allocator)

    assert reservation.slot_code == _SIBLING_CODE


async def test_lockless_entry_is_never_held() -> None:
    """An entry without a lock never waits for another entry's lock."""
    allocator = _shared_lock_allocator()
    await allocator.async_unregister_entry("entry-y")
    entry = cast(Any, allocator.hass).config_entries.async_get_entry("entry-x")
    lockless = AssociationTuple(
        True, None, None, 1, "b" * 32, AssociationMode.EXPLICIT_LOCKLESS
    )
    entry.data = MappingProxyType(lockless.merge_into_config({}))
    allocator._pending_adoption.discard("entry-x")

    assert not lock_holds.unobserved_lock_siblings(allocator, "entry-x")


@pytest.mark.parametrize("removed", [False, True], ids=["read", "removed"])
async def test_persistent_lock_hold_is_reported_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    removed: bool,
) -> None:
    """A hold past the grace period is reported once and withdrawn on end."""
    created: list[str] = []
    dismissed: list[str] = []
    monkeypatch.setattr(
        lock_holds,
        "async_create",
        lambda _hass, _message, **kwargs: created.append(kwargs["notification_id"]),
    )
    monkeypatch.setattr(
        lock_holds, "async_dismiss", lambda _hass, nid: dismissed.append(nid)
    )
    allocator = _shared_lock_allocator()
    await allocator.async_unregister_entry("entry-y")
    await _cycle_x(allocator)
    allocator._lock_holds["entry-y"] = (
        allocator._lock_holds["entry-y"][0] - ADOPTION_GATE_WARNING_SECONDS,
        False,
    )

    with caplog.at_level(logging.WARNING, logger=lock_holds.__name__):
        await _cycle_x(allocator)
        await _cycle_x(allocator)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Unit Y" in warnings[0].getMessage()
    assert "lock front" in warnings[0].getMessage()
    assert _SIBLING_CODE not in warnings[0].getMessage()
    notification_id = lock_holds.lock_hold_notification_id("entry-y")
    assert created == [notification_id]

    if removed:
        await allocator.async_mark_entry_removed("entry-y")
    else:
        await allocator.async_register_entry("entry-y")
        await _cycle_y(allocator, "front")
        await _cycle_x(allocator)

    assert dismissed == [notification_id]
    assert allocator._lock_holds == {}


@pytest.mark.parametrize("acknowledged", [True, False], ids=["acked", "rejected"])
async def test_protected_hold_release_waits_for_commit(
    monkeypatch: pytest.MonkeyPatch, acknowledged: bool
) -> None:
    """A protected store publishes a hold's end only with its commit."""
    dismissed: list[str] = []
    monkeypatch.setattr(
        lock_holds, "async_dismiss", lambda _hass, nid: dismissed.append(nid)
    )
    allocator = _shared_lock_allocator()
    await allocator.async_unregister_entry("entry-y")
    allocator._protection_required = True
    allocator._registry.code_ref_salt = "hold-salt"
    allocator._lock_holds["entry-y"] = (0.0, True)
    cast(Any, allocator.hass).data[DOMAIN] = {
        ALLOCATOR: allocator,
        PROTECTED_REGISTRY_STORE: SimpleNamespace(
            loaded_result=ProtectionLoadResult(
                ProtectionLoadState.VALID_V2
                if acknowledged
                else ProtectionLoadState.PROTECTIVE_UNKNOWN
            ),
            operation_snapshot_ready=lambda: True,
        ),
    }
    baseline = allocator._registry
    staged = clone_allocator(cast(AllocatorState, allocator))
    lock_holds.record_observed_lock(
        cast(Any, staged), "entry-y", ObservedLock("front", frozenset({2}))
    )
    lock_holds.report_lock_holds(cast(Any, staged))

    await async_commit_staged_registry(
        cast(AllocatorState, allocator), baseline, staged
    )

    if acknowledged:
        assert "entry-y" in allocator._observed_locks
        assert allocator._lock_holds == {}
        assert dismissed == [lock_holds.lock_hold_notification_id("entry-y")]
    else:
        assert allocator._observed_locks == {}
        assert allocator._lock_holds == {"entry-y": (0.0, True)}
        assert dismissed == []
