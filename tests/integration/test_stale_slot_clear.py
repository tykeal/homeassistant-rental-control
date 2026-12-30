# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear an expired managed slot whatever its door code records say."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.allocator.reissue_preview import (
    observe_managed_slots_without_mutation,
)
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.coordinator_helpers import code_allocation
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.coordinator_helpers.coordinator_reservation_shell import (  # noqa: E501
    CoordinatorReservationMixin,
)
from custom_components.rental_control.coordinator_helpers.reissue import (
    CodeResolutionRequest,
)
from custom_components.rental_control.event_overrides_helpers.shell_apply_clear import (
    clear_owner_arguments,
)
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.keymaster_operations import (
    prepare_verified_intent,
)
from custom_components.rental_control.keymaster_stale_clear import RESET_PROPERTIES
from custom_components.rental_control.reconciliation import ActionKind
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.reconciliation import compute_desired_plan
from custom_components.rental_control.util import OperationResult

from tests.integration.test_owner_slot_relocation import _Lock
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import (
    _register_recording_services,
)
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer

_SLOT = 16
_STALE_CODE = "4821"
_FUTURE_CODE = "7395"
_REMOVED = "removed-booking"
_PAST_ALIAS = f"past-booking:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
_FUTURE = "future-booking"
_SET_PROPERTIES = (
    "switch.code_slots:{slot}.enabled",
    "text.code_slots:{slot}.pin",
    "text.code_slots:{slot}.name",
)


def _owner(
    identity: str, slot: int | None, *, observed: bool = True
) -> AllocationOwner:
    """Return an adopted owner of this entry on the verified lock."""
    now = datetime.now(UTC).isoformat()
    return AllocationOwner(
        entry_id=_RC_ENTRY_ID,
        identity_key=identity,
        origin=AllocationOrigin.ADOPTED,
        lockname=_KM_ENTRY_ID if slot is not None else None,
        slot=slot,
        lock_observed=observed and slot is not None,
        first_seen=now,
        last_seen=now,
    )


def _field_owners() -> list[tuple[str, AllocationOwner]]:
    """Return the field ledger: a stale code in slot 16, the next guest unbound."""
    return [
        (_STALE_CODE, _owner(_REMOVED, _SLOT)),
        (_STALE_CODE, _owner(_PAST_ALIAS, _SLOT)),
        (_FUTURE_CODE, _owner(_FUTURE, None)),
    ]


async def _setup(hass, tmp_path: Path, owners: list[tuple[str, AllocationOwner]]):
    """Create a verified four-slot entry with ``owners`` and slot 16 occupied."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        empty_registry=True,
        start_slot=_SLOT,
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
    lock = _Lock(pins={_SLOT: owners[0][0]})
    coordinator._read_slot_snapshot = lock.read
    # The slot's persisted name mapping points at the same-name next guest.
    coordinator.get_persisted_slot_mappings = lambda: {_FUTURE: {"slot": _SLOT}}
    # The stale stay's name is still shown in the slot.
    name = coordinator.event_overrides.get_slot_name(_SLOT)
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], name)
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], lock.pins[_SLOT])
    return coordinator, store, allocator, lock, entity_ids


def _reset_slot(hass, entity_ids: dict[str, str], lock: _Lock, calls: list[int]):
    """Return a clear dispatcher that empties the slot like Keymaster's reset."""

    async def fire_clear(_coordinator: Any, slot: int, **kwargs: Any):
        """Empty the slot's name and PIN and confirm the clear.

        Like a verified reset, nothing is sent once the intent's dispatch
        guard no longer holds.
        """
        guard = getattr(kwargs.get("verified_intent"), "dispatch_guard", None)
        if guard is not None and not guard():
            return OperationResult(kind="clear", slot=slot, unconfirmed=True)
        calls.append(slot)
        lock.pins.pop(slot, None)
        hass.states.async_set(entity_ids[f"text.code_slots:{slot}.name"], "")
        hass.states.async_set(entity_ids[f"text.code_slots:{slot}.pin"], "")
        return OperationResult(kind="clear", slot=slot, confirmed=True)

    return fire_clear


def _observation(hass, lock: _Lock) -> CycleObservation:
    """Return the verified cycle observation of the four managed slots."""
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    return CycleObservation(
        entry_id=_RC_ENTRY_ID,
        lockname=_KM_ENTRY_ID,
        managed_slots=frozenset(range(_SLOT, _SLOT + 4)),
        observed_codes={code: slot for slot, code in lock.pins.items()},
        unreadable_slots=frozenset(lock.unreadable),
        keymaster_entry_id=_KM_ENTRY_ID,
        keymaster_generation=lifecycle.generation,
        slot_codes={
            slot: code
            for slot, code in lock.pins.items()
            if slot not in lock.unreadable
        },
    )


def _future_reservation() -> SimpleNamespace:
    """Return the next guest's planned reservation."""
    start = datetime.now(UTC) + timedelta(hours=2)
    end = start + timedelta(days=2)
    return SimpleNamespace(
        identity_key=_FUTURE,
        slot_name="Guest",
        slot_code=_FUTURE_CODE,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        display_slot_name="Guest",
    )


def _clear_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the clear refusal warnings logged so far."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "the clear of slot" in record.message
    ]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_field_stale_slot_is_cleared_released_and_reused(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """The field case: a stale code held by an alias and a removed booking.

    The slot's persisted mapping names the same-name next guest, whose
    owner is unbound, so it cannot carry the clear. The clear is carried
    by a stale owner of the slot instead, both stale owners are released
    once their code is gone, and the next guest is then written there.
    """
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, _field_owners()
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    overrides = coordinator.event_overrides
    action = SimpleNamespace(slot=_SLOT, identity_key=None, desired_id=None)
    future = SimpleNamespace(
        identity_key=_FUTURE,
        eligible=True,
        checked_out=False,
        missing_count=0,
        fingerprint_history=set(),
        protected_active=False,
        buffered_end=datetime.now(UTC) + timedelta(days=2),
    )
    arguments = clear_owner_arguments(coordinator, action, {_FUTURE: future})
    assert arguments == {"owner_identity_key": _FUTURE, "expired": True}

    caplog.set_level(logging.INFO)
    result = await overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, **arguments
    )

    assert result.confirmed
    assert _clear_warnings(caplog) == []
    assert calls == [_SLOT]
    loaded = store.loaded_result
    assert loaded.data["pending_fences"] == []
    assert [
        (item["fence_type"], item["resolution_kind"], item["slot"])
        for item in loaded.data["tombstones"]
    ] == [("pending_clear", "clear_confirmed", _SLOT)]
    assert (_SLOT, "clear") not in overrides._set_refusals

    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(_observation(hass, lock), {_FUTURE})
        released |= {item.identity_key for item in report.released}
    assert released == {_REMOVED, _PAST_ALIAS}
    assert allocator._registry.code_for_identity(_REMOVED) is None
    assert allocator._registry.code_for_identity(_PAST_ALIAS) is None
    assert store.loaded_result.state is ProtectionLoadState.VALID_V2

    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    written = await overrides._apply_set(
        coordinator, _SLOT, _future_reservation(), "next-guest"
    )

    assert written.confirmed
    assert hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.pin"]).state == (
        _FUTURE_CODE
    )
    owner = allocator._registry.record_for_identity(_FUTURE).owners[0]
    assert (owner.lockname, owner.slot) == (_KM_ENTRY_ID, _SLOT)
    assert calls == [_SLOT]


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("case", ["expired", "buffered", "current_owner", "excluded"])
async def test_stale_match_resets_only_expired_managed_content(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A same-name successor without a code must not hold expired content."""
    coordinator, store, _, lock, entity_ids = await _setup(
        hass, tmp_path, _field_owners()
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    now = datetime.now(UTC)
    start = now + timedelta(hours=2)
    if case == "current_owner":
        start = now - timedelta(days=2)
    end = now + timedelta(days=1)
    reservation = Reservation(
        identity_key=_FUTURE,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        summary="Guest",
        slot_name="Guest",
        display_slot_name="Guest",
        slot_code=_STALE_CODE if case == "current_owner" else None,
        code_provenance="manual_observed",
    )
    slot = ManagedSlot(
        _SLOT,
        managed=case != "excluded",
        status=SlotStatus.OCCUPIED,
        actual_name="Guest",
        actual_code=_STALE_CODE,
        actual_code_present=True,
        actual_start=now - timedelta(days=2),
        actual_end=now + timedelta(hours=1)
        if case == "buffered"
        else now - timedelta(days=1),
        date_range_enabled=True,
        persisted_identity_key=_FUTURE,
        code_owner_keys=frozenset({_FUTURE})
        if case == "current_owner"
        else frozenset(),
    )
    plan = compute_desired_plan([reservation], [slot], 1, "first", now)
    if case != "expired":
        assert [action.kind for action in plan.actions] == (
            [ActionKind.UPDATE_TIMES] if case == "current_owner" else []
        )
        return

    assert plan.selected == {}
    assert plan.overflow == {_FUTURE: "code_unavailable"}
    assert [action.kind for action in plan.actions] == [ActionKind.CLEAR]
    overrides = coordinator.event_overrides
    results = await overrides.async_apply_plan(
        coordinator, plan, {_FUTURE: reservation}
    )
    assert len(results) == 1 and results[0].confirmed
    assert calls == [_SLOT]
    assert lock.read(_SLOT).pin_state == ""

    reservation.slot_code = _FUTURE_CODE
    fresh_slots = observe_managed_slots_without_mutation(coordinator)
    assert fresh_slots[0].status is SlotStatus.FREE
    await code_allocation.async_resolve_codes(
        CodeResolutionRequest(
            hass, _RC_ENTRY_ID, _KM_ENTRY_ID, 4, fresh_slots, [reservation]
        )
    )
    assert reservation.slot_code == _FUTURE_CODE
    next_plan = compute_desired_plan([reservation], fresh_slots, 4, "next", now)
    assert next_plan.selected == {_FUTURE: _SLOT}
    await _register_recording_services(hass, store, entity_ids, [])
    results = await overrides.async_apply_plan(
        coordinator, next_plan, {_FUTURE: reservation}
    )
    assert len(results) == 1 and results[0].confirmed
    assert hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.pin"]).state == (
        _FUTURE_CODE
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_lone_stale_owner_is_released_after_its_slot_is_cleared(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single unfenced stale owner is recorded unseen, then released."""
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, [(_STALE_CODE, _owner(_REMOVED, _SLOT))]
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )
    # A repeated refresh finds the slot empty and does not reset it again.
    again = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )
    assert again.confirmed and calls == [_SLOT]
    unseen = await allocator.async_sweep(_observation(hass, lock), set())
    released = await allocator.async_sweep(_observation(hass, lock), set())

    assert result.confirmed and calls == [_SLOT]
    assert unseen.released == []
    assert [item.identity_key for item in released.released] == [_REMOVED]
    assert allocator._registry.records == {}
    assert store.loaded_result.state is ProtectionLoadState.VALID_V2


def test_slot_planned_for_a_stay_keeps_the_owner_path() -> None:
    """A clear the plan assigns to a reservation is not an expired clear."""
    action = SimpleNamespace(slot=_SLOT, identity_key=_FUTURE, desired_id=None)

    assert clear_owner_arguments(None, action, {}) == {"owner_identity_key": _FUTURE}


async def _former_guard(hass, coordinator, lock, condition: str) -> None:
    """Stand up a condition that used to refuse clearing the slot."""
    if condition == "unreadable":
        lock.unreadable.add(_SLOT)
    elif condition == "adoption_pending":
        allocator = get_allocator(hass)
        assert allocator is not None
        allocator._pending_adoption.add(_RC_ENTRY_ID)
    elif condition in ("pending_clear", "target_fenced"):
        owner, fence, properties = (
            (_REMOVED, "pending_clear", RESET_PROPERTIES)
            if condition == "pending_clear"
            else ("next-booking", "allocation", _SET_PROPERTIES)
        )
        assert await prepare_verified_intent(
            coordinator, _SLOT, owner, properties, fence
        )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    "condition",
    [
        "unreadable",
        "adoption_pending",
        "observation_not_current",
        "pending_clear",
        "target_fenced",
        "code_owner_current",
        "slot_owner_current",
        "code_owner_other_entry",
        "slot_owner_other_entry",
        "current_alias",
    ],
)
async def test_expired_slot_is_cleared_despite_former_guards(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    """No record, fence, hold or adoption state keeps an expired slot's code."""
    owners = _field_owners()
    current = _owner(_FUTURE + "-now", _SLOT, observed=False)
    alias = f"current-booking:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
    extra = {
        "code_owner_current": (_STALE_CODE, _owner(_FUTURE + "-now", None)),
        "slot_owner_current": ("6043", current),
        "code_owner_other_entry": (
            _STALE_CODE,
            replace(_owner("neighbor-booking", None), entry_id="neighbor-rc"),
        ),
        "slot_owner_other_entry": (
            "2604",
            replace(_owner("neighbor-booking", _SLOT), entry_id="neighbor-rc"),
        ),
        "current_alias": (_STALE_CODE, _owner(alias, _SLOT)),
        "target_fenced": ("6043", _owner("next-booking", _SLOT)),
    }.get(condition)
    if extra is not None:
        owners.append(extra)
    coordinator, _store, _allocator, lock, entity_ids = await _setup(
        hass, tmp_path, owners
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    await _former_guard(hass, coordinator, lock, condition)
    if condition == "observation_not_current":
        monkeypatch.setattr(
            cycle_requests, "verified_observation_identity", lambda *_args: None
        )

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        preflight_read=True,
        owner_identity_key=_FUTURE,
        expired=True,
    )

    assert result.confirmed and calls == [_SLOT]
    assert _SLOT not in lock.pins
    assert (_SLOT, "clear") not in coordinator.event_overrides._set_refusals


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("slot", [_SLOT, 20])
async def test_slots_outside_the_managed_range_are_never_cleared(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot: int
) -> None:
    """An excluded slot, or one outside the entry's range, keeps its code."""
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, [*_field_owners(), ("2604", _owner("kept-code", 20))]
    )
    lock.pins[20] = "2604"
    if slot == _SLOT:
        entry = coordinator.config_entry
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_EXCLUDED_SLOTS: [{"slot": _SLOT, "reason": "x"}]},
        )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator, slot, preflight_read=True, expired=True
    )

    assert result.unconfirmed and calls == []
    assert coordinator.event_overrides._set_refusals[(slot, "clear")] == (
        "target_unmanaged"
    )
    assert lock.pins[slot] in (_STALE_CODE, "2604")
    assert allocator._registry.code_for_identity("kept-code") == "2604"
    assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert store.loaded_result.data["pending_fences"] == []


def _reimporting_keymaster(
    hass, entity_ids: dict[str, str], lock: _Lock, calls: list[str]
) -> list[bool]:
    """Register a Keymaster whose reset re-imports the PIN the lock reports.

    Keymaster rebuilds a reset slot with no PIN and imports the lock's
    usercode into it. An empty PIN text is recorded locally while the lock
    delete is still pending, unless the returned switch makes it fail.
    """
    failing = [False]
    pin_entity = entity_ids[f"text.code_slots:{_SLOT}.pin"]

    async def reset(call) -> None:
        """Blank the name and re-import whatever PIN the lock reports."""
        calls.append("reset")
        hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "")
        hass.states.async_set(pin_entity, lock.pins.get(_SLOT, ""))

    async def set_text(call) -> None:
        """Record the text locally, as Keymaster's text entity does."""
        calls.append("set_text")
        if failing[0]:
            raise RuntimeError("lock busy")
        hass.states.async_set(call.data["entity_id"], call.data["value"])

    hass.services.async_register("button", "press", reset)
    hass.services.async_register("text", "set_value", set_text)
    return failing


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_stale_pin_reimported_by_reset_is_cleared_after_a_failure(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale slot clears even though Keymaster's reset keeps its PIN.

    A failed clear and a PIN emptied while the lock still holds it both
    stay pending with the code reserved and count toward escalation; once
    the lock itself reports the slot empty, the next attempt confirms the
    clear and resets the failure count.
    """
    from custom_components.rental_control import util

    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, [(_STALE_CODE, _owner(_REMOVED, _SLOT))]
    )
    lock.pins[_SLOT] = _STALE_CODE
    pin_entity = entity_ids[f"text.code_slots:{_SLOT}.pin"]
    hass.states.async_set(pin_entity, _STALE_CODE)
    original_deps = util._keymaster_deps

    async def immediate_sleep(_delay: float) -> None:
        """Skip Keymaster settle delays."""

    monkeypatch.setattr(
        util, "_keymaster_deps", lambda: replace(original_deps(), sleep=immediate_sleep)
    )
    calls: list[str] = []
    failing = _reimporting_keymaster(hass, entity_ids, lock, calls)

    async def clear() -> Any:
        """Run one expired clear of the stale slot."""
        calls.clear()
        return await coordinator.event_overrides._apply_clear(
            coordinator, _SLOT, preflight_read=True, expired=True
        )

    def pending() -> list[str]:
        """Return the pending fence types."""
        return [
            fence["fence_type"] for fence in store.loaded_result.data["pending_fences"]
        ]

    failing[0] = True
    first = await clear()
    assert not first.confirmed
    assert hass.states.get(pin_entity).state == _STALE_CODE
    assert pending() == ["pending_clear"]

    failing[0] = False
    second = await clear()
    assert not second.confirmed and second.lingering_pin
    assert calls == ["reset", "set_text"]
    assert hass.states.get(pin_entity).state == ""
    assert pending() == ["pending_clear"]
    assert _SLOT in coordinator.event_overrides._pending_clear_slots
    assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE

    # Keymaster may publish unconfirmed occupancy after the PIN clear; RC
    # keeps retrying the clear rather than blocking on the unreadable slot.
    lock.unreadable.add(_SLOT)
    coordinator._slot_mappings = {}
    observed = CoordinatorReservationMixin._observe_managed_slots(coordinator)
    assert observed[0].status is SlotStatus.PENDING_CLEAR
    plan = compute_desired_plan([], observed, 4, "next", datetime.now(UTC))
    assert [(a.kind, a.slot) for a in plan.actions] == [(ActionKind.RETRY_CLEAR, _SLOT)]
    allocation = cycle_requests.build_cycle_observation(
        _RC_ENTRY_ID, _KM_ENTRY_ID, observed
    )
    assert allocation.unreadable_slots == {_SLOT}
    lock.unreadable.discard(_SLOT)

    def sync() -> None:
        """Publish the PIN the lock reports, as a Keymaster refresh does."""
        hass.states.async_set(pin_entity, lock.pins.get(_SLOT, ""))

    sync()
    third = await clear()
    assert not third.confirmed and third.lingering_pin
    assert calls == ["reset", "set_text"]
    assert pending() == ["pending_clear"]
    assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert coordinator.event_overrides._retry_counts[_SLOT] == 3

    del lock.pins[_SLOT]
    sync()
    fourth = await clear()
    assert fourth.confirmed
    assert _SLOT not in coordinator.event_overrides._pending_clear_slots
    assert coordinator.event_overrides._retry_counts[_SLOT] == 0
