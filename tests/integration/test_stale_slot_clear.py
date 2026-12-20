# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear a managed slot only stale door code records stand for."""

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
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.coordinator_helpers import door_code_alerts
from custom_components.rental_control.coordinator_helpers import slot_write_diagnostics
from custom_components.rental_control.event_overrides_helpers.shell_apply_clear import (
    clear_owner_arguments,
)
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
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
    assert arguments == {
        "owner_identity_key": _FUTURE,
        "current_keys": frozenset({_FUTURE}),
        "current_slots": {},
    }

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
        coordinator, _SLOT, preflight_read=True, current_keys=frozenset()
    )
    # A repeated refresh finds the slot empty and does not reset it again.
    again = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, current_keys=frozenset()
    )
    assert again.confirmed and calls == [_SLOT]
    unseen = await allocator.async_sweep(_observation(hass, lock), set())
    released = await allocator.async_sweep(_observation(hass, lock), set())

    assert result.confirmed and calls == [_SLOT]
    assert unseen.released == []
    assert [item.identity_key for item in released.released] == [_REMOVED]
    assert allocator._registry.records == {}
    assert store.loaded_result.state is ProtectionLoadState.VALID_V2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_in_stay_override_is_kept_until_the_stay_ends(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """An operator's PIN for the current stay is kept, then cleared after it.

    Refusals are warned once per slot and reason and exported to
    diagnostics and the missing-code Repair reason.
    """
    alias = f"current-booking:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
    coordinator, store, _allocator, lock, entity_ids = await _setup(
        hass, tmp_path, [("9150", _owner(alias, _SLOT))]
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    overrides = coordinator.event_overrides
    caplog.set_level(logging.INFO)

    for _ in range(3):
        refused = await overrides._apply_clear(
            coordinator,
            _SLOT,
            preflight_read=True,
            owner_identity_key=_FUTURE,
            current_keys=frozenset({"current-booking"}),
        )
        assert refused.unconfirmed

    assert calls == [] and lock.pins == {_SLOT: "9150"}
    assert store.loaded_result.data["pending_fences"] == []
    warnings = _clear_warnings(caplog)
    assert len(warnings) == 1 and "code_owner_current" in warnings[0]
    assert "9150" not in warnings[0]
    rows: list[dict[str, Any]] = [{"slot": _SLOT}, {"slot": _SLOT + 1}]
    slot_write_diagnostics.annotate(coordinator, None, rows)
    assert [row["last_clear_refusal"] for row in rows] == ["code_owner_current", None]
    assert door_code_alerts._reason(overrides._set_refusals, _SLOT) == (
        "clear_code_owner_current"
    )

    cleared = await overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, current_keys=frozenset()
    )

    assert cleared.confirmed and calls == [_SLOT]
    assert (_SLOT, "clear") not in overrides._set_refusals
    assert "authorized to write slot 16 (clear) again" in caplog.text


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        ("unreadable", "slot_unreadable"),
        ("excluded", "target_unmanaged"),
        ("unverified", "observation_not_current"),
        ("current_owner", "code_owner_current"),
        ("current_bound_owner", "slot_owner_current"),
        ("other_entry", "code_owner_other_entry"),
    ],
)
async def test_unproven_stale_slot_is_never_cleared(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
    reason: str,
) -> None:
    """Without fresh verified proof the slot keeps its code and its owners."""
    owners = _field_owners()
    if condition == "current_owner":
        owners.append((_STALE_CODE, _owner(_FUTURE + "-now", _SLOT, observed=False)))
    if condition == "current_bound_owner":
        owners.append(("6043", _owner(_FUTURE + "-now", _SLOT, observed=False)))
    if condition == "other_entry":
        neighbor = replace(_owner("neighbor-booking", None), entry_id="neighbor-rc")
        owners.append((_STALE_CODE, neighbor))
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, owners
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    if condition == "unreadable":
        lock.unreadable.add(_SLOT)
    elif condition == "excluded":
        entry = coordinator.config_entry
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_EXCLUDED_SLOTS: [{"slot": _SLOT, "reason": "x"}]},
        )
    elif condition == "unverified":
        monkeypatch.setattr(
            cycle_requests, "verified_observation_identity", lambda *_args: None
        )
    before = deepcopy(store.loaded_result.data["pending_fences"])

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        preflight_read=True,
        owner_identity_key=_FUTURE,
        current_keys=frozenset({_FUTURE, _FUTURE + "-now"}),
    )

    assert result.unconfirmed and calls == []
    assert coordinator.event_overrides._set_refusals[(_SLOT, "clear")] == reason
    assert store.loaded_result.data["pending_fences"] == before
    assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_codes_outside_the_managed_range_are_never_cleared(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale owner bound outside the entry's range never carries a clear."""
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, [*_field_owners(), ("2604", _owner("kept-code", 20))]
    )
    lock.pins[20] = "2604"
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator, 20, preflight_read=True, current_keys=frozenset()
    )

    assert result.unconfirmed and calls == []
    assert coordinator.event_overrides._set_refusals[(20, "clear")] == (
        "target_unmanaged"
    )
    assert lock.pins[20] == "2604"
    assert allocator._registry.code_for_identity("kept-code") == "2604"
    assert store.loaded_result.data["pending_fences"] == []
