# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Move a ledger owner to its planned slot only on verified evidence."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.allocator.reissue_holds import (
    forced_release_hold_key,
)
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.coordinator_helpers import code_allocation
from custom_components.rental_control.coordinator_helpers.models import (
    KeymasterSlotSnapshot,
)
from custom_components.rental_control.coordinator_helpers.reissue import (
    CodeResolutionRequest,
)
from custom_components.rental_control.event_overrides_helpers.set_refusals import (
    ledger_refusal_reason,
)
from custom_components.rental_control.event_overrides_helpers.set_refusals import (
    report_set_refusal,
)
from custom_components.rental_control.event_overrides_helpers.shell_apply import (
    _SET_REQUIRED_PROPERTIES,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_owner_relocation import (
    async_relocate_owner_for_planned_set,
)
from custom_components.rental_control.reconciliation import ActionKind
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.reconciliation.actions import (
    classify_matched_desired_slot,
)

from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer

_START = 16
_IDENTITY = "relocated-reservation"
_CODE = "4821"
_OTHER_CODE = "7395"


def _set_properties(slot: int) -> tuple[str, ...]:
    """Return the capabilities a verified SET requires for ``slot``."""
    return tuple(key.format(slot=slot) for key in _SET_REQUIRED_PROPERTIES)


@dataclass
class _Lock:
    """Fake physical readback for the managed slots of the verified lock."""

    pins: dict[int, str] = field(default_factory=dict)
    unreadable: set[int] = field(default_factory=set)
    reads: int = 0
    after_reads: tuple[int, dict[int, str]] | None = None

    def read(self, slot: int) -> KeymasterSlotSnapshot:
        """Return one slot's snapshot, applying a scheduled change."""
        self.reads += 1
        if self.after_reads is not None and self.reads > self.after_reads[0]:
            self.pins.update(self.after_reads[1])
        if slot in self.unreadable:
            return KeymasterSlotSnapshot(slot=slot)
        return KeymasterSlotSnapshot(
            slot=slot, name_state="", pin_state=self.pins.get(slot, "")
        )


def _owner(
    identity: str,
    lockname: str | None,
    slot: int | None,
    *,
    observed: bool = False,
) -> AllocationOwner:
    """Return an adopted owner of this entry at the given location."""
    now = datetime.now(UTC).isoformat()
    return AllocationOwner(
        entry_id=_RC_ENTRY_ID,
        identity_key=identity,
        origin=AllocationOrigin.PREFERRED,
        lockname=lockname,
        slot=slot,
        lock_observed=observed,
        first_seen=now,
        last_seen=now,
    )


async def _setup(
    hass,
    tmp_path: Path,
    owners: list[tuple[str, AllocationOwner]],
) -> tuple[Any, Any, Any, _Lock]:
    """Create a verified four-slot entry whose ledger holds ``owners``."""
    coordinator, store, _entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        empty_registry=True,
        start_slot=_START,
        slot_count=4,
    )
    allocator = get_allocator(hass)
    assert allocator is not None
    allocator._pending_adoption.clear()
    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    now = datetime.now(UTC).isoformat()
    for code, owner in owners:
        staged._registry.add_owner(code, len(code), owner, staged.code_ref(code), now)
    added = await async_commit_staged_registry(allocator, baseline, staged)
    assert added.state is ProtectionLoadState.VALID_V2
    lock = _Lock()
    coordinator._read_slot_snapshot = lock.read
    return coordinator, store, allocator, lock


def _location(allocator: Any, identity: str = _IDENTITY) -> tuple[Any, Any]:
    """Return an identity's ledger lock and slot."""
    record = allocator._registry.record_for_identity(identity)
    owner = next(item for item in record.owners if item.identity_key == identity)
    return owner.lockname, owner.slot


def _fences(store: Any) -> list[dict[str, Any]]:
    """Return the acknowledged durable fences."""
    return list(store.loaded_result.data["pending_fences"])


async def _relocate(coordinator: Any, slot: int = _START) -> str | None:
    """Run the SET path's relocation for the planned ``slot``."""
    return await async_relocate_owner_for_planned_set(
        coordinator, slot, _IDENTITY, _set_properties(slot)
    )


async def _prepare(hass, slot: int = _START):
    """Prepare the verified SET intent for the planned ``slot``."""
    return await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=slot,
        owner_identity_key=_IDENTITY,
        required_properties=_set_properties(slot),
        allow_native_empty_text=True,
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fenced_owner_move_resolves_its_old_fence(hass, tmp_path: Path) -> None:
    """The field case: fenced at ledger slot 18, planned 16, both verified empty.

    The move commits before any write; the old slot's allocation fence is
    tombstoned as released and only the planned slot is fenced.
    """
    coordinator, store, allocator, _lock = await _setup(
        hass, tmp_path, [(_CODE, _owner(_IDENTITY, _KM_ENTRY_ID, 18))]
    )
    assert await _prepare(hass, 18) is not None
    old_fence = _fences(store)[0]
    assert await _prepare(hass) is None

    assert await _relocate(coordinator) is None

    assert _location(allocator) == (_KM_ENTRY_ID, _START)
    assert [fence["slot"] for fence in _fences(store)] == [_START]
    tombstones = store.loaded_result.data["tombstones"]
    assert [(item["fence_id"], item["resolution_kind"]) for item in tombstones] == [
        (old_fence["fence_id"], "owner_released")
    ]
    references = ledger_allocation_references(
        store.loaded_result.data, _RC_ENTRY_ID, _IDENTITY
    )
    assert references is not None and references[2] == _START
    assert _fences(store)[0]["owner_ref"] == references[0]
    intent = await _prepare(hass)
    assert intent is not None and intent.slot == _START
    assert await _relocate(coordinator) is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def testlockless_owner_binds_only_after_adoption(hass, tmp_path: Path) -> None:
    """A lock-link change leaves lockless owners; they bind once adopted."""
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, [(_CODE, _owner(_IDENTITY, None, None))]
    )
    allocator._readoption_barriers[_RC_ENTRY_ID] = _KM_ENTRY_ID
    assert await _relocate(coordinator) == "adoption_pending"
    del allocator._readoption_barriers[_RC_ENTRY_ID]
    allocator._pending_adoption.add(_RC_ENTRY_ID)
    assert await _relocate(coordinator) == "adoption_pending"
    assert _location(allocator) == (None, None)
    assert _fences(store) == []
    allocator._pending_adoption.clear()
    lock.unreadable.add(19)
    assert await _relocate(coordinator, 17) == "slots_unreadable"
    assert _location(allocator) == (None, None)
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_EXCLUDED_SLOTS: [{"slot": 19, "reason": "dead"}]},
    )

    # An operator-excluded unreadable slot does not block, as elsewhere.
    assert await _relocate(coordinator, 17) is None

    assert _location(allocator) == (_KM_ENTRY_ID, 17)
    assert [fence["slot"] for fence in _fences(store)] == [17]
    assert await _prepare(hass, 17) is not None


async def _pending_clear_at_old_slot(hass, coordinator, lock) -> None:
    """Leave a pending clear fence on the owner's old slot."""
    assert await _prepare(hass, 18) is not None
    clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=18,
        owner_identity_key=_IDENTITY,
        required_properties=(
            "button.code_slots:18.reset",
            "text.code_slots:18.name",
            "text.code_slots:18.pin",
        ),
        fence_type="pending_clear",
    )
    assert clear is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("code_on_old_slot", "code_observed"),
        ("code_on_other_slot", "code_observed"),
        ("old_slot_unreadable", "source_unreadable"),
        ("other_slot_unreadable", "slots_unreadable"),
        ("target_operator_code", "target_not_free"),
        ("target_unreadable", "target_not_free"),
        ("target_observed_owner", "target_claimed"),
        ("never_fenced", "owner_unfenced"),
        ("other_lock", "owner_other_lock"),
        ("observed_owner", "owner_observed"),
        ("reissue_hold", "owner_held"),
        ("shared_record", "owner_shared"),
        ("pending_clear", "source_pending_clear"),
        ("target_fenced", "target_fenced"),
        ("changed_during_commit", "relocation_commit_refused"),
    ],
)
async def test_unsafe_relocation_is_refused_without_change(
    hass, tmp_path: Path, case: str, reason: str
) -> None:
    """Missing or contrary evidence leaves the ledger and fences untouched."""
    lockname = "other-keymaster" if case == "other_lock" else _KM_ENTRY_ID
    owners = [
        (_CODE, _owner(_IDENTITY, lockname, 18, observed=case == "observed_owner"))
    ]
    if case == "target_observed_owner":
        owners.append(
            (_OTHER_CODE, _owner("other-guest", _KM_ENTRY_ID, 16, observed=True))
        )
    if case == "target_fenced":
        owners.append((_OTHER_CODE, _owner("other-guest", _KM_ENTRY_ID, 16)))
    if case == "reissue_hold":
        hold = forced_release_hold_key(_IDENTITY, _RC_ENTRY_ID, _KM_ENTRY_ID, 18)
        owners.append((_OTHER_CODE, _owner(hold, _KM_ENTRY_ID, 18)))
    if case == "shared_record":
        owners.append((_CODE, _owner("sharing-guest", None, None)))
    coordinator, store, allocator, lock = await _setup(hass, tmp_path, owners)
    if case == "target_fenced":
        fenced = await async_prepare_verified_operation_intent(
            hass,
            _RC_ENTRY_ID,
            slot=16,
            owner_identity_key="other-guest",
            required_properties=_set_properties(16),
            allow_native_empty_text=True,
        )
        assert fenced is not None
    if case == "pending_clear":
        await _pending_clear_at_old_slot(hass, coordinator, lock)
    elif case not in {"never_fenced", "other_lock"}:
        assert await _prepare(hass, 18) is not None
    lock.pins.update(
        {
            "code_on_old_slot": {18: _CODE},
            "code_on_other_slot": {19: _CODE},
            "target_operator_code": {16: "9150"},
        }.get(case, {})
    )
    lock.unreadable |= {
        "old_slot_unreadable": {18},
        "other_slot_unreadable": {19},
        "target_unreadable": {16},
    }.get(case, set())
    if case == "changed_during_commit":
        lock.after_reads = (4, {16: "9150"})
    ledger = deepcopy(allocator._registry)
    fences = _fences(store)

    assert await _relocate(coordinator) == reason

    assert allocator._registry == ledger
    assert _fences(store) == fences
    assert await _prepare(hass) is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_relocation_never_bypasses_a_bound_owner(hass, tmp_path: Path) -> None:
    """An owner already at the planned slot defers to the normal write path."""
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, [(_CODE, _owner(_IDENTITY, _KM_ENTRY_ID, _START))]
    )
    lock.unreadable.add(_START)

    assert await _relocate(coordinator) is None
    assert lock.reads == 0
    assert _fences(store) == []


def test_refused_write_warning_is_deduplicated(caplog) -> None:
    """Each slot warns once per reason and is forgotten once a write proceeds."""
    logger = logging.getLogger("tests.set_refusals")
    overrides = SimpleNamespace(_set_refusals={}, _logger=logger)
    coordinator = SimpleNamespace(config_entry=SimpleNamespace(entry_id="entry-a"))

    with caplog.at_level(logging.INFO, logger=logger.name):
        report_set_refusal(overrides, coordinator, 16, "owner_other_lock")
        report_set_refusal(overrides, coordinator, 16, "owner_other_lock")
        report_set_refusal(overrides, coordinator, 17, "owner_other_lock")
        report_set_refusal(overrides, coordinator, 16, "target_not_free")
        report_set_refusal(overrides, coordinator, 16, None)
        report_set_refusal(overrides, coordinator, 16, None)
        report_set_refusal(overrides, coordinator, 16, "target_not_free")
        report_set_refusal(overrides, coordinator, 16, "owner_unbound", "update_times")
        report_set_refusal(overrides, coordinator, 16, "owner_unbound", "update_times")

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 5
    assert all("entry-a" in message for message in warnings)
    assert all("Nothing was written" in message for message in warnings)
    assert "allocated door code into slot 16" in warnings[0]
    assert "(owner_other_lock)" in warnings[0]
    assert "slot 17" in warnings[1]
    assert "(target_not_free)" in warnings[2]
    assert "access dates of slot 16" in warnings[4]
    assert overrides._set_refusals == {
        (16, "set"): "target_not_free",
        (17, "set"): "owner_other_lock",
        (16, "update_times"): "owner_unbound",
    }
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1


def _guest(start: datetime) -> Reservation:
    """Return the protected active reservation that owns ``_IDENTITY``."""
    end = start + timedelta(days=3)
    return Reservation(
        identity_key=_IDENTITY,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        summary="Reserved: Synthetic Guest",
        slot_name="Synthetic Guest",
        display_slot_name="RC Synthetic Guest",
        slot_code=_CODE,
        protected_active=True,
    )


def _observed(lock: _Lock, start: datetime) -> list[ManagedSlot]:
    """Return the managed slots as the cycle observes them."""
    slots = []
    for number in range(_START, _START + 4):
        pin = lock.pins.get(number)
        slots.append(
            ManagedSlot(
                slot=number,
                managed=True,
                status=SlotStatus.OCCUPIED if pin else SlotStatus.FREE,
                actual_name="RC Synthetic Guest" if pin else None,
                actual_code=pin,
                actual_code_present=bool(pin),
                actual_start=start if pin else None,
                actual_end=start + timedelta(days=3) if pin else None,
            )
        )
    return slots


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("bound_first", [False, True])
async def test_operator_code_in_matched_slot_is_never_overwritten(
    hass, tmp_path: Path, bound_first: bool
) -> None:
    """A protected guest's hand-programmed code wins over its allocation.

    The field case: after a lock-link change the guest's ledger owner is
    lockless with a re-issued code, while the operator has programmed a
    different code into the guest's matched slot. Every cycle must keep
    the observed code, plan no write, and leave relocation untouched;
    a later hand re-override must stick the same way.
    """
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, [(_CODE, _owner(_IDENTITY, None, None))]
    )
    if bound_first:
        assert await _relocate(coordinator) is None
    location = _location(allocator)
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)

    for operator_code in ("9150", "9150", "6043", "6043"):
        lock.pins[_START] = operator_code
        guest = _guest(start)
        slots = _observed(lock, start)
        await code_allocation.async_resolve_codes(
            CodeResolutionRequest(hass, _RC_ENTRY_ID, _KM_ENTRY_ID, 4, slots, [guest])
        )

        assert guest.slot_code == operator_code
        assert guest.code_source == "adopted"
        assert classify_matched_desired_slot(slots[0], guest)[0] is ActionKind.NOOP
        # A bound owner defers to the normal write path, which plans no
        # write here; a lockless one is now held by the observed alias.
        assert await _relocate(coordinator) == (None if bound_first else "owner_held")
        assert allocator._registry.code_for_identity(_IDENTITY) == _CODE
        assert _location(allocator) == location


_FUTURE = {"future-a": "3172", "future-b": "5284", "future-c": "6396"}


def _future(identity: str, start: datetime) -> Reservation:
    """Return a future reservation planned into a free managed slot."""
    end = start + timedelta(days=2)
    return Reservation(
        identity_key=identity,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        summary=f"Reserved: {identity}",
        slot_name=identity,
        display_slot_name=f"RC {identity}",
        slot_code="0000",
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_field_lockless_owners_bind_free_slots_and_keep_guest(
    hass, tmp_path: Path
) -> None:
    """Field state after a lockless switch back to the same lock.

    Four lockless owners; the active guest's matched slot holds an
    operator-kept code different from its allocation, and the three
    future bookings plan SETs into free slots. The future owners bind
    and may be written with their existing codes; the guest is never
    bound to the occupied slot, re-issued or overwritten, and its date
    update is refused with a reason rather than silently.
    """
    owners = [(_CODE, _owner(_IDENTITY, None, None))]
    owners += [(code, _owner(key, None, None)) for key, code in _FUTURE.items()]
    coordinator, store, allocator, lock = await _setup(hass, tmp_path, owners)
    lock.pins[_START] = "9150"
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    guest = _guest(start)
    future = [
        _future(key, start + timedelta(days=7 * n)) for n, key in enumerate(_FUTURE, 1)
    ]
    await code_allocation.async_resolve_codes(
        CodeResolutionRequest(
            hass,
            _RC_ENTRY_ID,
            _KM_ENTRY_ID,
            4,
            _observed(lock, start),
            [guest, *future],
        )
    )
    assert guest.slot_code == "9150"
    assert [item.slot_code for item in future] == list(_FUTURE.values())

    for slot, (identity, code) in enumerate(_FUTURE.items(), _START + 1):
        assert (
            await async_relocate_owner_for_planned_set(
                coordinator, slot, identity, _set_properties(slot)
            )
            is None
        )
        assert _location(allocator, identity) == (_KM_ENTRY_ID, slot)
        assert allocator._registry.code_for_identity(identity) == code
        intent = await async_prepare_verified_operation_intent(
            hass,
            _RC_ENTRY_ID,
            slot=slot,
            owner_identity_key=identity,
            required_properties=_set_properties(slot),
            allow_native_empty_text=True,
        )
        assert intent is not None

    assert await _relocate(coordinator) == "owner_held"
    assert _location(allocator) == (None, None)
    assert allocator._registry.code_for_identity(_IDENTITY) == _CODE
    assert lock.pins == {_START: "9150"}
    assert sorted(fence["slot"] for fence in _fences(store)) == [17, 18, 19]
    assert ledger_refusal_reason(coordinator, _START, _IDENTITY) == "owner_unbound"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_set_skipped_by_emptiness_check_is_reported(
    hass, tmp_path: Path, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An authorized SET that the pre-write check blocks still warns once."""
    coordinator, _store, _allocator, _lock = await _setup(
        hass, tmp_path, [(_CODE, _owner(_IDENTITY, None, None))]
    )
    overrides = coordinator.event_overrides

    async def _occupied(*_args: Any, **_kwargs: Any) -> bool:
        """Report the target slot as not confirmed empty."""
        return False

    monkeypatch.setattr(overrides, "_slot_confirmed_empty", _occupied)
    now = datetime.now(UTC)
    reservation = SimpleNamespace(
        identity_key=_IDENTITY,
        slot_name="Guest",
        slot_code=_CODE,
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=2),
        buffered_start=now + timedelta(hours=1),
        buffered_end=now + timedelta(hours=2),
        display_slot_name="Guest",
    )

    with caplog.at_level(logging.INFO):
        for plan_id in ("first", "second"):
            result = await overrides._apply_set(
                coordinator, _START, reservation, plan_id
            )
            assert result.unconfirmed

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    refusals = [m for m in messages if "(target_not_free)" in m]
    assert len(refusals) == 1
    assert not any("authorized to write slot" in m for m in messages)
    assert overrides._set_refusals == {(_START, "set"): "target_not_free"}
