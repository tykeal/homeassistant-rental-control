# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verified slot reads treat Keymaster's native-empty ``unknown`` as cleared."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
import importlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event
from homeassistant.core import EventStateChangedData
from homeassistant.core import State
import pytest

from custom_components.rental_control import util
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.coordinator_helpers import adoption_gate
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.coordinator_helpers import unreadable_slots
from custom_components.rental_control.coordinator_helpers.coordinator_setup_shell import (
    CoordinatorSetupMixin,
)
from custom_components.rental_control.coordinator_helpers.keymaster_observation import (
    classify_slot,
)
from custom_components.rental_control.keymaster_identity import CapabilityStatus
from custom_components.rental_control.keymaster_identity import resolve_capability
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.keymaster_releases import import_keymaster_release
from tests.fixtures.keymaster_releases import remove_imported_package
from tests.integration.test_verified_consumer_dispatch import _CODE
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _OWNER_IDENTITY
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RELEASES
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import (
    _register_recording_services,
)
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer

_DATE_KEYS = (
    f"datetime.code_slots:{_SLOT}.accesslimit_date_range_start",
    f"datetime.code_slots:{_SLOT}.accesslimit_date_range_end",
)
_TEXT_KEYS = (f"text.code_slots:{_SLOT}.name", f"text.code_slots:{_SLOT}.pin")


async def _observe(hass) -> tuple[Any, Any, Any]:
    """Read and classify the managed slot through the verified lifecycle."""
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    reader: Any = CoordinatorSetupMixin()
    reader.hass = hass
    reader._entry_id = _RC_ENTRY_ID
    snapshot = reader._read_verified_slot_snapshot(_SLOT, lifecycle)
    managed_slot, _actual = classify_slot(snapshot, None)
    observation = cycle_requests.build_cycle_observation(
        _RC_ENTRY_ID,
        lifecycle.keymaster_entry_id,
        [managed_slot],
        keymaster_entry_id=lifecycle.keymaster_entry_id,
        keymaster_generation=lifecycle.generation,
    )
    return lifecycle, managed_slot, observation


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize("empty_state", ("", "unknown"))
async def test_verified_empty_slot_reads_as_free(
    hass,
    tmp_path: Path,
    release: str,
    empty_state: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Empty name, PIN and dates read as a free slot and open the gate."""
    coordinator, _store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        release,
        native_empty_text=empty_state == "unknown",
    )
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    generation = lifecycle.generation
    for property_key in _DATE_KEYS:
        hass.states.async_set(entity_ids[property_key], empty_state)
    await hass.async_block_till_done()

    lifecycle, managed_slot, observation = await _observe(hass)

    assert lifecycle.generation == generation
    for property_key in (*_TEXT_KEYS, *_DATE_KEYS):
        assert hass.states.get(entity_ids[property_key]).state == empty_state
        if empty_state == "unknown":
            assert (
                lifecycle.current[property_key].status is CapabilityStatus.UNKNOWN_STATE
            )
    assert managed_slot.status is SlotStatus.FREE
    assert managed_slot.actual_code is None
    assert managed_slot.actual_start is None
    assert observation.unreadable_slots == frozenset()
    assert adoption_gate.evaluate(observation, [], [managed_slot]).complete

    caplog.set_level(logging.WARNING)
    unreadable_slots.report_unreadable_slots(
        hass, _RC_ENTRY_ID, coordinator.lockname, sorted(observation.unreadable_slots)
    )
    await hass.async_block_till_done()
    assert "cannot read managed" not in caplog.text
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    assert unreadable_slots.unreadable_slots_notification_id(_RC_ENTRY_ID) not in (
        notifications
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize(
    ("state", "attributes"),
    (
        ("unavailable", {}),
        ("unknown", {"restored": True}),
        ("unknown", {"masked": True}),
    ),
)
async def test_verified_nonlive_slot_text_stays_unreadable(
    hass,
    tmp_path: Path,
    release: str,
    state: str,
    attributes: dict[str, bool],
) -> None:
    """Unavailable, restored and masked text still withhold issuance."""
    await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    entity_id = lifecycle.current[_TEXT_KEYS[1]].entity_id
    hass.states.async_set(entity_id, state, attributes=attributes)
    await hass.async_block_till_done()

    _lifecycle, managed_slot, observation = await _observe(hass)

    assert managed_slot.status is SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset({_SLOT})
    gate = adoption_gate.evaluate(observation, [], [managed_slot])
    assert not gate.complete
    assert gate.unreadable_slots == frozenset({_SLOT})


async def _immediate_sleep(_delay: float) -> None:
    """Skip Keymaster settle delays in verified consumer tests."""


def _reservation() -> SimpleNamespace:
    """Return one reservation for the consumer's acknowledged owner."""
    now = datetime.now(UTC)
    return SimpleNamespace(
        identity_key=_OWNER_IDENTITY,
        slot_name="Guest",
        slot_code=_CODE,
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=2),
        buffered_start=now + timedelta(hours=1),
        buffered_end=now + timedelta(hours=2),
        display_slot_name="Guest",
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize(
    ("date_state", "attributes", "confirmed"),
    (
        ("unknown", {}, True),
        ("unavailable", {}, False),
        ("unknown", {"restored": True}, False),
    ),
)
async def test_verified_set_into_cleared_slot_with_native_empty_dates(
    hass,
    tmp_path: Path,
    release: str,
    date_state: str,
    attributes: dict[str, bool],
    confirmed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fully cleared slot reports unknown dates and still accepts a set."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    for property_key in _DATE_KEYS:
        hass.states.async_set(entity_ids[property_key], date_state, attributes)
    await hass.async_block_till_done()
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )

    result = await coordinator.event_overrides._apply_set(
        coordinator, _SLOT, _reservation(), f"native-dates-{release}-{date_state}"
    )

    assert result.confirmed is confirmed
    if confirmed:
        start = hass.states.get(entity_ids[_DATE_KEYS[0]])
        assert start is not None and start.state != "unknown"
    else:
        assert events == []


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_verified_clear_presses_never_pressed_reset_button(
    hass,
    tmp_path: Path,
    release: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reset button that was never pressed reports unknown yet still clears."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    reset_id = entity_ids[f"button.code_slots:{_SLOT}.reset"]
    for property_key in _DATE_KEYS:
        hass.states.async_set(entity_ids[property_key], "unknown")
    hass.states.async_set(reset_id, "unknown")
    await hass.async_block_till_done()
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)

    async def press(call) -> None:
        """Emulate Keymaster clearing the slot to native ``None`` values."""
        events.append({"domain": "button", "entity_id": call.data["entity_id"]})
        hass.states.async_set(reset_id, datetime.now(UTC).isoformat())
        for property_key in (*_TEXT_KEYS, *_DATE_KEYS):
            hass.states.async_set(entity_ids[property_key], "unknown")

    hass.services.async_register("button", "press", press)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )
    overrides = coordinator.event_overrides
    set_result = await overrides._apply_set(
        coordinator, _SLOT, _reservation(), f"reset-set-{release}"
    )
    assert set_result.confirmed

    clear_result = await overrides._apply_clear(
        coordinator, _SLOT, owner_identity_key=_OWNER_IDENTITY
    )

    assert clear_result.confirmed
    assert events[-1] == {"domain": "button", "entity_id": reset_id}
    lifecycle, managed_slot, _observation = await _observe(hass)
    assert managed_slot.status is SlotStatus.FREE
    assert lifecycle.current[f"button.code_slots:{_SLOT}.reset"].ready


def _keymaster_reports_masked(hass, entity_ids: dict[str, str], masked: object) -> None:
    """Mirror Keymaster after a write-only lock reports ``in_use`` with no code.

    Keymaster keeps the slot's name and PIN as ``None`` (published as
    ``unknown``) and records the slot in its private ``masked_code_slots``.
    """
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    kmlock = SimpleNamespace(masked_code_slots=masked)
    hass.data["keymaster"] = {
        "coordinator": SimpleNamespace(kmlocks={lifecycle.keymaster_entry_id: kmlock})
    }
    for property_key in (*_TEXT_KEYS, *_DATE_KEYS):
        hass.states.async_set(entity_ids[property_key], "unknown")


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize(
    ("masked", "readable"),
    (
        pytest.param({_SLOT}, False, id="masked-in-use"),
        pytest.param({_SLOT + 1}, True, id="other-slot-masked"),
        pytest.param([_SLOT], True, id="unexpected-shape-parity"),
    ),
)
async def test_verified_masked_keymaster_slot_is_unreadable(
    hass,
    tmp_path: Path,
    release: str,
    masked: object,
    readable: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An occupied slot whose PIN cannot be read is neither free nor writable."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    _keymaster_reports_masked(hass, entity_ids, masked)
    await hass.async_block_till_done()

    _lifecycle, managed_slot, observation = await _observe(hass)

    if readable:
        assert managed_slot.status is SlotStatus.FREE
        assert observation.unreadable_slots == frozenset()
        return
    assert managed_slot.status is SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset({_SLOT})
    assert not adoption_gate.evaluate(observation, [], [managed_slot]).complete

    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )
    result = await coordinator.event_overrides._apply_set(
        coordinator, _SLOT, _reservation(), f"masked-{release}"
    )

    assert not result.confirmed
    assert events == []


def _install_real_kmlock(hass, storage: Path, release: str) -> Any:
    """Expose an actual upstream ``KeymasterLock`` the way Keymaster stores it."""
    module_name = "custom_components.keymaster"
    import_keymaster_release(release, storage.parent / f"kmlock-{release}", module_name)
    try:
        lock_module = importlib.import_module(f"{module_name}.lock")
        kmlock = lock_module.KeymasterLock(
            lock_name="Selected lock",
            lock_entity_id="lock.selected_physical_lock",
            keymaster_config_entry_id=_KM_ENTRY_ID,
        )
    finally:
        remove_imported_package(module_name)
    assert kmlock.masked_code_slots == set()
    hass.data["keymaster"] = {
        "coordinator": SimpleNamespace(kmlocks={_KM_ENTRY_ID: kmlock})
    }
    return kmlock


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize(
    ("unknown_text", "mask_at", "retain_override"),
    (
        ("pin", None, False),
        ("pin", "before-event", False),
        ("pin", "settle", False),
        ("pin", "override-lock", False),
        ("name", None, False),
        ("name", "before-event", False),
        ("name", "settle", False),
        ("pin", None, True),
        ("pin", "before-event", True),
        ("pin", "settle", True),
        ("pin", "override-lock", True),
    ),
)
async def test_feedback_rechecks_real_keymaster_masking(
    hass,
    tmp_path: Path,
    release: str,
    unknown_text: str,
    mask_at: str | None,
    retain_override: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Masking only the private set between event and update drops feedback.

    With ``retain_override`` the slot keeps its real ``_CODE`` override and a
    PIN event reports the native-empty PIN, so masked feedback must leave the
    live code untouched instead of clearing it.
    """
    coordinator, _store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    kmlock = _install_real_kmlock(hass, tmp_path / ".storage", release)
    readable = {"name": ("pin", "5678"), "pin": ("name", "Visitor")}[unknown_text]
    hass.states.async_set(
        entity_ids[f"text.code_slots:{_SLOT}.{readable[0]}"], readable[1]
    )
    enabled_id = entity_ids[f"switch.code_slots:{_SLOT}.enabled"]
    hass.states.async_set(enabled_id, "on")
    await hass.async_block_till_done()
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    unknown_key = f"text.code_slots:{_SLOT}.{unknown_text}"
    assert hass.states.get(entity_ids[unknown_key]).state == "unknown"
    assert lifecycle.current[unknown_key].status is CapabilityStatus.UNKNOWN_STATE
    coordinator.async_request_refresh = AsyncMock()
    coordinator.update_event_overrides = (
        RentalControlCoordinator.update_event_overrides.__get__(
            coordinator, RentalControlCoordinator
        )
    )
    overrides = coordinator.event_overrides
    if retain_override:
        assert overrides.overrides[_SLOT]["slot_code"] == _CODE
        retained_name = overrides.overrides[_SLOT]["slot_name"]
    else:
        overrides._overrides.pop(_SLOT)
    updates: list[tuple[str, str, bool]] = []
    update_entered = asyncio.Event()
    real_update = overrides.async_update

    async def recording_update(slot, slot_code, slot_name, *args, **kwargs):
        """Record which values feedback tried to apply and whether it applied."""
        update_entered.set()
        accepted = await real_update(slot, slot_code, slot_name, *args, **kwargs)
        updates.append((slot_code, slot_name, accepted))
        return accepted

    monkeypatch.setattr(overrides, "async_update", recording_update)
    original_deps = util._state_deps()

    async def settle(_delay: float) -> None:
        """Mask the slot in Keymaster's private set while feedback settles."""
        if mask_at == "settle":
            kmlock.masked_code_slots.add(_SLOT)

    monkeypatch.setattr(
        util, "_state_deps", lambda: replace(original_deps, sleep=settle)
    )
    trigger_id = enabled_id
    old_state = None
    if retain_override:
        trigger_id = entity_ids[unknown_key]
        old_state = State(trigger_id, _CODE)
    event: Event[EventStateChangedData] = Event(
        EVENT_STATE_CHANGED,
        {
            "entity_id": trigger_id,
            "old_state": old_state,
            "new_state": hass.states.get(trigger_id),
        },
    )

    caplog.set_level(logging.WARNING)
    if mask_at == "before-event":
        kmlock.masked_code_slots.add(_SLOT)
    if mask_at == "override-lock":
        async with overrides._lock:
            task = hass.async_create_task(
                util.handle_state_change(hass, coordinator.config_entry, event)
            )
            await asyncio.wait_for(update_entered.wait(), 5)
            for _ in range(10):
                await asyncio.sleep(0)
            # Feedback is now parked on the held lock inside async_update.
            assert overrides._lock.locked()
            assert update_entered.is_set()
            assert not task.done()
            kmlock.masked_code_slots.add(_SLOT)
        await task
    else:
        await util.handle_state_change(hass, coordinator.config_entry, event)

    no_name_warning = "code but no readable name" in caplog.text
    if retain_override:
        if mask_at is None:
            # Unmasked native-empty PIN clears the retained code.
            assert [update[:2] for update in updates] == [("", retained_name)]
            assert [update[2] for update in updates] == [True]
            assert overrides.overrides[_SLOT]["slot_code"] == ""
            return
        assert overrides.overrides[_SLOT]["slot_code"] == _CODE
        assert overrides.overrides[_SLOT]["slot_name"] == retained_name
        assert all(not update[2] for update in updates)
        assert len(updates) == (1 if mask_at == "override-lock" else 0)
        coordinator.async_request_refresh.assert_not_awaited()
        return
    if mask_at is None:
        if unknown_text == "pin":
            # Unmasked native-empty PIN is consumed as cleared feedback.
            assert [update[:2] for update in updates] == [("", "Visitor")]
            assert overrides.overrides[_SLOT]["slot_code"] == ""
        else:
            # Unmasked native-empty name is read as empty, then refused.
            assert no_name_warning
            assert updates == []
        return
    assert not no_name_warning
    assert (
        resolve_capability(
            hass, _KM_ENTRY_ID, unknown_key, generation=lifecycle.generation
        ).status
        is CapabilityStatus.MASKED
    )
    if mask_at == "override-lock":
        # The update reached EventOverrides and its lock-held guard refused it.
        assert [update[2] for update in updates] == [False]
    else:
        assert updates == []
    assert overrides.overrides.get(_SLOT) is None
    coordinator.async_request_refresh.assert_not_awaited()
