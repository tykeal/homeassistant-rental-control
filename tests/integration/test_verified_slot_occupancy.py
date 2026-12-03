# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Keymaster slot occupancy attributes gate empty verified reads."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event
from homeassistant.core import EventStateChangedData
from homeassistant.core import State
import pytest

from custom_components.rental_control import util
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.coordinator_helpers import adoption_gate
from custom_components.rental_control.event_overrides_helpers import shell_apply_clear
from custom_components.rental_control.keymaster_identity import CapabilityStatus
from custom_components.rental_control.keymaster_identity import resolve_capability
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.state_handler_capabilities import (
    fresh_slot_capabilities,
)

from tests.fixtures.keymaster_releases import KEYMASTER_BASELINE
from tests.integration.test_verified_consumer_dispatch import _CODE
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _OWNER_IDENTITY
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RELEASES
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import KEYMASTER_TEXT_FIXTURE
from tests.integration.test_verified_consumer_dispatch import (
    _register_recording_services,
)
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer
from tests.integration.test_verified_native_empty_read import _DATE_KEYS
from tests.integration.test_verified_native_empty_read import _TEXT_KEYS
from tests.integration.test_verified_native_empty_read import _immediate_sleep
from tests.integration.test_verified_native_empty_read import _install_real_kmlock
from tests.integration.test_verified_native_empty_read import _observe
from tests.integration.test_verified_native_empty_read import _reservation

_PIN_KEY = _TEXT_KEYS[1]
_MASKED = CapabilityStatus.MASKED
_UNCONFIRMED = CapabilityStatus.OCCUPANCY_UNCONFIRMED
_UNSET: Any = object()


def _lifecycle(hass) -> Any:
    """Return the consumer's verified Keymaster lifecycle."""
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    return lifecycle


async def _setup(
    hass,
    tmp_path: Path,
    release: str = KEYMASTER_BASELINE,
    *,
    real_runtime: bool = False,
) -> tuple[Any, Any, Any]:
    """Create a verified consumer backed by real Keymaster text entities."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        release,
        native_empty_text=True,
        real_keymaster_runtime=real_runtime,
    )
    for property_key in _DATE_KEYS:
        hass.states.async_set(entity_ids[property_key], "unknown")
    await hass.async_block_till_done()
    return coordinator, store, entity_ids


def _publish(
    hass,
    *,
    pin: str | None = None,
    in_use: object = False,
    unreadable: object = False,
    name: Any = _UNSET,
) -> None:
    """Push a Keymaster slot update to the real text entities."""
    fixture = hass.data[KEYMASTER_TEXT_FIXTURE]
    slot = fixture.lock.code_slots[_SLOT]
    slot.pin = pin
    slot.lock_in_use = in_use
    slot.pin_unreadable = unreadable
    if name is not _UNSET:
        slot.name = name
    fixture.coordinator.async_set_updated_data({})


async def _keymaster_sync(hass, **slot: Any) -> None:
    """Publish a Keymaster slot update and let listeners settle."""
    _publish(hass, **slot)
    await hass.async_block_till_done()


def _occupancy(hass, entity_id: str) -> dict[str, Any]:
    """Return the Keymaster occupancy attributes published on one entity."""
    attributes = hass.states.get(entity_id).attributes
    return {key: attributes.get(key) for key in ("in_use", "pin_unreadable")}


async def _assert_unreadable(
    hass, expected: CapabilityStatus, *, cached: bool = True
) -> None:
    """Assert the PIN resolves to ``expected`` and the slot blocks issuance.

    ``cached`` also requires the lifecycle snapshot to hold ``expected``, so
    a stale native-empty resolution cannot satisfy the check.
    """
    lifecycle, managed_slot, observation = await _observe(hass)
    assert managed_slot.status is SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset({_SLOT})
    assert not adoption_gate.evaluate(observation, [], [managed_slot]).complete
    fresh = resolve_capability(
        hass, _KM_ENTRY_ID, _PIN_KEY, generation=lifecycle.generation
    )
    assert fresh.status is expected
    if cached:
        assert lifecycle.current[_PIN_KEY].status is expected


async def _assert_free(hass) -> None:
    """Assert the managed slot reads as free and allows issuance."""
    _lifecycle, managed_slot, observation = await _observe(hass)
    assert managed_slot.status is SlotStatus.FREE
    assert observation.unreadable_slots == frozenset()
    assert adoption_gate.evaluate(observation, [], [managed_slot]).complete


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("empty_pin", ("", None))
async def test_unsynced_empty_slot_waits_for_keymaster_sync(
    hass, tmp_path: Path, empty_pin: str | None
) -> None:
    """``in_use`` stays unconfirmed until a sync reports the slot empty."""
    _coordinator, _store, entity_ids = await _setup(hass, tmp_path)
    await _keymaster_sync(hass, pin=empty_pin, in_use=None)
    state = hass.states.get(entity_ids[_PIN_KEY])
    assert state.state == ("" if empty_pin == "" else "unknown")
    assert state.attributes["in_use"] is None

    await _assert_unreadable(hass, _UNCONFIRMED)

    await _keymaster_sync(hass, pin=empty_pin, in_use=False)

    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("empty_pin", ("", None))
@pytest.mark.parametrize(
    ("in_use", "unreadable", "expected"),
    (
        pytest.param(True, False, _MASKED, id="in-use"),
        pytest.param(True, True, _MASKED, id="in-use-unreadable"),
        pytest.param(False, True, _MASKED, id="inconsistent-unreadable"),
        pytest.param(None, True, _MASKED, id="unsynced-unreadable"),
        pytest.param("yes", False, _UNCONFIRMED, id="invalid-in-use"),
        pytest.param(False, None, _UNCONFIRMED, id="invalid-unreadable"),
    ),
)
async def test_occupied_empty_looking_slot_is_never_written(
    hass,
    tmp_path: Path,
    empty_pin: str | None,
    in_use: object,
    unreadable: object,
    expected: CapabilityStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published occupancy blocks reads and writes without a private mask."""
    coordinator, store, entity_ids = await _setup(hass, tmp_path)
    kmlock = _install_real_kmlock(hass, tmp_path / "km", KEYMASTER_BASELINE)
    await _keymaster_sync(hass, pin=empty_pin, in_use=in_use, unreadable=unreadable)
    assert kmlock.masked_code_slots == set()

    await _assert_unreadable(hass, expected)

    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )
    result = await coordinator.event_overrides._apply_set(
        coordinator, _SLOT, _reservation(), f"occupied-{in_use}-{unreadable}"
    )

    assert not result.confirmed
    assert events == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_private_mask_overrides_stale_published_free(
    hass, tmp_path: Path
) -> None:
    """A newly masked slot is not freed by a stale ``in_use: false``."""
    await _setup(hass, tmp_path)
    kmlock = _install_real_kmlock(hass, tmp_path / "km", KEYMASTER_BASELINE)
    await _assert_free(hass)

    kmlock.masked_code_slots.add(_SLOT)

    # Nothing is published, so only a fresh resolution sees the mask.
    assert _lifecycle(hass).current[_PIN_KEY].status is (CapabilityStatus.UNKNOWN_STATE)
    await _assert_unreadable(hass, _MASKED, cached=False)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_clear_stays_unconfirmed_until_next_sync(hass, tmp_path: Path) -> None:
    """Keymaster resets ``in_use`` on clear, so the slot waits for a sync."""
    await _setup(hass, tmp_path)
    await _keymaster_sync(hass, pin="2718", in_use=True)
    lifecycle, managed_slot, _observation = await _observe(hass)
    assert managed_slot.status is not SlotStatus.FREE
    assert lifecycle.current[_PIN_KEY].ready

    await _keymaster_sync(hass, pin=None, in_use=None)
    await _assert_unreadable(hass, _UNCONFIRMED)

    await _keymaster_sync(hass, pin=None, in_use=False)
    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_readable_pin_ignores_unconfirmed_occupancy(hass, tmp_path: Path) -> None:
    """A PIN with a value is read normally before the first sync."""
    await _setup(hass, tmp_path)

    await _keymaster_sync(hass, pin="2718", in_use=None)

    lifecycle, managed_slot, observation = await _observe(hass)
    assert lifecycle.current[_PIN_KEY].status is CapabilityStatus.READY
    assert lifecycle.current[_TEXT_KEYS[0]].ready or (
        lifecycle.current[_TEXT_KEYS[0]].status is CapabilityStatus.UNKNOWN_STATE
    )
    assert managed_slot.status is not SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("empty_pin", ("", None))
@pytest.mark.parametrize(
    ("in_use", "unreadable", "expected"),
    (
        pytest.param(None, False, _UNCONFIRMED, id="free-to-unsynced"),
        pytest.param(True, False, _MASKED, id="free-to-in-use"),
        pytest.param(False, True, _MASKED, id="free-to-unreadable"),
    ),
)
async def test_attribute_only_change_revokes_free_pin(
    hass,
    tmp_path: Path,
    empty_pin: str | None,
    in_use: bool | None,
    unreadable: bool,
    expected: CapabilityStatus,
) -> None:
    """Occupancy attributes revoke vacancy, retaining identity only for uncertainty."""
    _coordinator, _store, entity_ids = await _setup(hass, tmp_path)
    await _keymaster_sync(hass, pin=empty_pin)
    await _assert_free(hass)
    lifecycle = _lifecycle(hass)
    cached = dict(lifecycle.current)
    generation = lifecycle.generation
    assert cached[_PIN_KEY].status in {
        CapabilityStatus.READY,
        CapabilityStatus.UNKNOWN_STATE,
    }
    assert _PIN_KEY in fresh_slot_capabilities(hass, cached, _SLOT)
    before = hass.states.get(entity_ids[_PIN_KEY])

    await _keymaster_sync(hass, pin=empty_pin, in_use=in_use, unreadable=unreadable)

    after = hass.states.get(entity_ids[_PIN_KEY])
    assert after.state == before.state
    assert after.attributes != before.attributes
    if expected is _UNCONFIRMED:
        assert lifecycle.generation == generation
    else:
        assert lifecycle.generation > generation
    await _assert_unreadable(hass, expected)
    assert _PIN_KEY not in fresh_slot_capabilities(hass, cached, _SLOT)
    assert _TEXT_KEYS[0] in fresh_slot_capabilities(hass, cached, _SLOT)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("change_at", ("settle", "override-lock"))
@pytest.mark.parametrize(
    "in_use",
    (
        pytest.param(False, id="confirmed-control"),
        pytest.param(None, id="unsynced"),
        pytest.param(True, id="in-use"),
    ),
)
async def test_feedback_rechecks_occupancy_before_clearing_live_code(
    hass,
    tmp_path: Path,
    change_at: str,
    in_use: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Occupancy published mid-feedback keeps the live code override.

    The PIN event reports a confirmed empty PIN. Only the occupancy
    attributes change, either while the handler settles or while its update
    waits on the override lock. The real lifecycle listener sees the change.
    """
    await _run_occupancy_feedback(
        hass, tmp_path, monkeypatch, change_at, in_use, stale_lifecycle=False
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("change_at", ("settle", "override-lock"))
@pytest.mark.parametrize(
    "in_use",
    (
        pytest.param(False, id="confirmed-control"),
        pytest.param(None, id="unsynced"),
        pytest.param(True, id="in-use"),
    ),
)
async def test_feedback_fresh_occupancy_check_beats_stale_lifecycle(
    hass,
    tmp_path: Path,
    change_at: str,
    in_use: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feedback guard's own fresh read blocks a stale native-empty PIN.

    Lifecycle invalidation is suppressed for the event window, so the cached
    snapshot and generation still say the PIN is a readable empty value. Only
    the fresh resolution of the real HA entity can see the new occupancy.
    """
    await _run_occupancy_feedback(
        hass, tmp_path, monkeypatch, change_at, in_use, stale_lifecycle=True
    )


async def _run_occupancy_feedback(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change_at: str,
    in_use: bool | None,
    *,
    stale_lifecycle: bool,
) -> None:
    """Change only occupancy during PIN feedback and check the live code."""
    coordinator, _store, entity_ids = await _setup(hass, tmp_path)
    hass.states.async_set(entity_ids[f"switch.code_slots:{_SLOT}.enabled"], "on")
    await _keymaster_sync(hass, name="Visitor")
    pin_id = entity_ids[_PIN_KEY]
    assert hass.states.get(pin_id).state == "unknown"
    assert _lifecycle(hass).current[_PIN_KEY].status is CapabilityStatus.UNKNOWN_STATE
    coordinator.async_request_refresh = AsyncMock()
    coordinator.update_event_overrides = (
        RentalControlCoordinator.update_event_overrides.__get__(
            coordinator, RentalControlCoordinator
        )
    )
    overrides = coordinator.event_overrides
    assert overrides.overrides[_SLOT]["slot_code"] == _CODE
    retained_name = overrides.overrides[_SLOT]["slot_name"]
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
    lifecycle = _lifecycle(hass)
    generation = lifecycle.generation
    if stale_lifecycle:

        def keep_stale_snapshot(*_args: Any) -> None:
            """Drop lifecycle invalidation so the cached snapshot stays stale."""

        for name in ("_invalidate_and_schedule", "_refresh_native_empty_resolution"):
            monkeypatch.setattr(lifecycle, name, keep_stale_snapshot)
    original_deps = util._state_deps()

    async def settle(_delay: float) -> None:
        """Publish only the new occupancy while feedback settles."""
        if change_at == "settle":
            _publish(hass, in_use=in_use)

    monkeypatch.setattr(
        util, "_state_deps", lambda: replace(original_deps, sleep=settle)
    )
    event: Event[EventStateChangedData] = Event(
        EVENT_STATE_CHANGED,
        {
            "entity_id": pin_id,
            "old_state": State(pin_id, _CODE),
            "new_state": hass.states.get(pin_id),
        },
    )

    if change_at == "override-lock":
        async with overrides._lock:
            task = hass.async_create_task(
                util.handle_state_change(hass, coordinator.config_entry, event)
            )
            await asyncio.wait_for(update_entered.wait(), 5)
            # Feedback is parked on the held lock inside async_update.
            assert overrides._lock.locked()
            assert not task.done()
            _publish(hass, in_use=in_use)
        await task
    else:
        await util.handle_state_change(hass, coordinator.config_entry, event)
    await hass.async_block_till_done()

    assert hass.states.get(pin_id).attributes["in_use"] is in_use
    if stale_lifecycle:
        assert lifecycle.generation == generation
        assert lifecycle.current[_PIN_KEY].status is CapabilityStatus.UNKNOWN_STATE
        fresh = resolve_capability(hass, _KM_ENTRY_ID, _PIN_KEY, generation=generation)
        assert fresh.status is (
            CapabilityStatus.UNKNOWN_STATE
            if in_use is False
            else _UNCONFIRMED
            if in_use is None
            else _MASKED
        )
    if in_use is False:
        assert updates == [("", retained_name, True)]
        assert overrides.overrides[_SLOT]["slot_code"] == ""
        return
    assert overrides.overrides[_SLOT]["slot_code"] == _CODE
    assert overrides.overrides[_SLOT]["slot_name"] == retained_name
    assert all(not update[2] for update in updates)
    assert len(updates) == (1 if change_at == "override-lock" else 0)
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_real_keymaster_clear_waits_for_sync_before_free(
    hass, tmp_path: Path
) -> None:
    """Drive the packaged baseline coordinator through mask, clear and sync.

    Only the lock provider is faked. Keymaster's own ``_sync_usercode`` and
    ``clear_pin_from_lock`` update the slot, and its per-lock coordinator
    publishes the real text entity attributes Rental Control reads.
    """
    _coordinator, _store, entity_ids = await _setup(hass, tmp_path, real_runtime=True)
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    manager, kmlock = runtime.manager, runtime.lock
    provider = kmlock.provider
    pin_id = entity_ids[_PIN_KEY]

    async def lock_reports(*, in_use: bool) -> None:
        """Feed one provider usercode report through Keymaster's sync."""
        await manager._sync_usercode(
            kmlock, runtime.code_slot(slot_num=_SLOT, code=None, in_use=in_use)
        )
        manager.async_schedule_keymaster_notifications([_KM_ENTRY_ID])
        await hass.async_block_till_done()

    assert _occupancy(hass, pin_id) == {
        "in_use": None,
        "pin_unreadable": False,
    }
    await _assert_unreadable(hass, _UNCONFIRMED)

    # A write-only lock reports an occupied slot without a readable code.
    provider.async_refresh_usercode.return_value = runtime.code_slot(
        slot_num=_SLOT, code=None, in_use=True
    )
    await lock_reports(in_use=True)
    assert kmlock.masked_code_slots == {_SLOT}
    assert _occupancy(hass, pin_id) == {
        "in_use": True,
        "pin_unreadable": True,
    }
    await _assert_unreadable(hass, _MASKED)

    assert await manager.clear_pin_from_lock(
        _KM_ENTRY_ID, _SLOT, clear_from_kmlock=True
    )
    await hass.async_block_till_done()
    provider.async_clear_usercode.assert_awaited_once_with(_SLOT)
    assert kmlock.masked_code_slots == set()
    assert hass.states.get(pin_id).state == ""
    assert _occupancy(hass, pin_id) == {"in_use": None, "pin_unreadable": False}
    await _assert_unreadable(hass, _UNCONFIRMED)

    await lock_reports(in_use=False)
    assert _occupancy(hass, pin_id) == {
        "in_use": False,
        "pin_unreadable": False,
    }
    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_rc_reset_stays_pending_until_keymaster_confirms_free(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While occupancy is unconfirmed, a clear is neither confirmed nor repeated.

    The reset dispatch runs through the verified pending-clear intent into
    the packaged baseline ``reset_code_slot`` through a stubbed button service
    with a fake provider.
    Once Keymaster confirms the slot empty, the same clear completes.
    """
    coordinator, store, entity_ids = await _setup(hass, tmp_path, real_runtime=True)
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    manager, kmlock = runtime.manager, runtime.lock
    provider = kmlock.provider
    pin_id = entity_ids[_PIN_KEY]
    hass.states.async_set(entity_ids[f"switch.code_slots:{_SLOT}.enabled"], "on")

    async def lock_reports(*, code: str | None, in_use: bool) -> None:
        """Feed one provider usercode report through Keymaster's sync."""
        await manager._sync_usercode(
            kmlock, runtime.code_slot(slot_num=_SLOT, code=code, in_use=in_use)
        )
        manager.async_schedule_keymaster_notifications([_KM_ENTRY_ID])
        await hass.async_block_till_done()

    kmlock.code_slots[_SLOT].name = "Guest"
    await lock_reports(code=_CODE, in_use=True)
    assert hass.states.get(pin_id).state == _CODE
    assert _occupancy(hass, pin_id) == {"in_use": True, "pin_unreadable": False}
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    presses: list[str] = []

    async def keymaster_reset_button(call) -> None:
        """Run the packaged reset with its provider refresh deferred.

        Keymaster's own button uses ``defer_refresh=False``. Deferring here
        deliberately holds the window before a provider sync reports
        occupancy; not every real reset necessarily has that window.
        """
        presses.append(call.data["entity_id"])
        await manager.reset_code_slot(_KM_ENTRY_ID, _SLOT, defer_refresh=True)
        manager.async_schedule_keymaster_notifications([_KM_ENTRY_ID])
        await asyncio.sleep(0)

    hass.services.async_register("button", "press", keymaster_reset_button)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )
    overrides = coordinator.event_overrides
    reservation = _reservation()
    overrides._overrides[_SLOT] = overrides._override_dict(
        _CODE, "Guest", reservation.start, reservation.end
    )

    def pending_clear_fences() -> list[dict[str, Any]]:
        """Return the durable pending-clear fences for the managed slot."""
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
        return [
            fence
            for fence in loaded.data["pending_fences"]
            if fence["fence_type"] == "pending_clear" and fence["slot"] == _SLOT
        ]

    result = await overrides._apply_clear(
        coordinator, _SLOT, owner_identity_key=_OWNER_IDENTITY
    )
    await hass.async_block_till_done()

    # The real reset cleared the lock, but Keymaster has not synced occupancy.
    assert presses == [entity_ids[f"button.code_slots:{_SLOT}.reset"]]
    provider.async_clear_usercode.assert_awaited_once_with(_SLOT)
    assert hass.states.get(pin_id).state == "unknown"
    assert _occupancy(hass, pin_id) == {"in_use": None, "pin_unreadable": False}
    assert result.unconfirmed and not result.confirmed
    fence = pending_clear_fences()
    assert len(fence) == 1
    assert fence[0]["original_km_entry_id"] == allocation.keymaster_entry_id
    assert _SLOT in overrides.pending_clear_slots
    await _assert_unreadable(hass, _UNCONFIRMED)

    # A retry before sync is refused while preparing its verified intent,
    # so it neither reaches the preflight read nor repeats the reset.
    prepared: list[Any] = []
    preflights: list[int] = []
    original_prepare = shell_apply_clear.prepare_verified_intent
    original_preflight = overrides._preflight_clear_result

    async def recording_prepare(*args: Any, **kwargs: Any) -> Any:
        """Record the verified pending-clear intent preparation result."""
        intent = await original_prepare(*args, **kwargs)
        prepared.append(intent)
        return intent

    async def recording_preflight(*args: Any, **kwargs: Any) -> Any:
        """Record whether the clear preflight read was reached."""
        preflights.append(_SLOT)
        return await original_preflight(*args, **kwargs)

    monkeypatch.setattr(shell_apply_clear, "prepare_verified_intent", recording_prepare)
    monkeypatch.setattr(overrides, "_preflight_clear_result", recording_preflight)
    retry = await overrides._apply_clear(
        coordinator, _SLOT, owner_identity_key=_OWNER_IDENTITY, preflight_read=True
    )
    assert retry.unconfirmed and not retry.confirmed
    assert prepared == [None]
    assert preflights == []
    assert len(presses) == 1
    provider.async_clear_usercode.assert_awaited_once()
    assert pending_clear_fences() == fence
    assert _SLOT in overrides.pending_clear_slots

    await lock_reports(code=None, in_use=False)
    assert _occupancy(hass, pin_id) == {"in_use": False, "pin_unreadable": False}
    done = await overrides._apply_clear(
        coordinator, _SLOT, owner_identity_key=_OWNER_IDENTITY, preflight_read=True
    )

    assert done.confirmed
    # Confirmed empty now admits the intent and the preflight read resolves it.
    assert len(prepared) == 2 and prepared[1] is not None
    assert preflights == [_SLOT]
    assert len(presses) == 1
    provider.async_clear_usercode.assert_awaited_once()
    assert pending_clear_fences() == []
    assert _SLOT not in overrides.pending_clear_slots
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        tombstone["fence_id"] == fence[0]["fence_id"]
        and tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_occupancy_attributes_follow_the_keymaster_release(
    hass, tmp_path: Path, release: str
) -> None:
    """Supported Keymaster publishes occupancy and keeps empty slots free."""
    await _setup(hass, tmp_path, release)
    attributes = hass.states.get(
        _lifecycle(hass).current[_PIN_KEY].entity_id
    ).attributes

    assert "in_use" in attributes
    assert "pin_unreadable" in attributes
    await _assert_free(hass)
