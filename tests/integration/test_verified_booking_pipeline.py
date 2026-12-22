# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile bookings through the allocator and packaged Keymaster feedback."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
import secrets
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import Mock

from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import ServiceCall
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control import keymaster_feedback_listener
from custom_components.rental_control import state_handlers
from custom_components.rental_control import util
from custom_components.rental_control.allocator import registry_snapshot
from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.reissue_holds import (
    forced_release_hold_key,
)
from custom_components.rental_control.allocator.reissue_service import (
    SERVICE_FORCE_REISSUE,
)
from custom_components.rental_control.allocator.reissue_service import (
    register_force_reissue_service,
)
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import DEFAULT_MAX_RETRY_CYCLES
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import UNSUB_LISTENERS
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.coordinator_helpers import reissue
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.keymaster_lifecycle import (
    start_keymaster_lifecycle,
)
from custom_components.rental_control.keymaster_lifecycle import (
    stop_keymaster_lifecycle,
)
from custom_components.rental_control.keymaster_lifecycle_tracker import (
    KeymasterEntityLifecycle,
)
from custom_components.rental_control.keymaster_operation_models import (
    VerifiedOperationIntent,
)
from custom_components.rental_control.keymaster_slot_operations import (
    async_keymaster_slot_operation,
)
from custom_components.rental_control.startup_readability import (
    reset_startup_readability_watcher,
)

from tests.fixtures.keymaster_releases import KEYMASTER_BASELINE
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import KEYMASTER_TEXT_FIXTURE
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer


def _install_native_event_trace(
    monkeypatch: pytest.MonkeyPatch,
    trace: list[tuple[Any, ...]],
    active_intents: dict[int, VerifiedOperationIntent],
) -> None:
    """Observe both original listeners and dispatches without changing their order."""
    original_handler = KeymasterEntityLifecycle._handle_state_change

    @callback
    def trace_lifecycle(tracker, event) -> None:
        """Record the exact native PIN event and identity epoch before and after."""
        entity_id = event.data["entity_id"]
        resolution = next(
            (
                item
                for item in tracker._resolutions.values()
                if item.entity_id == entity_id
            ),
            None,
        )
        before = tracker.generation
        original_handler(tracker, event)
        if resolution is not None and resolution.identity.property_key.endswith(".pin"):
            trace.append(
                (
                    event,
                    "lifecycle",
                    before,
                    tracker.generation,
                    resolution.status.value,
                )
            )

    monkeypatch.setattr(
        KeymasterEntityLifecycle, "_handle_state_change", trace_lifecycle
    )
    original_suppression = state_handlers._should_ignore_suppressed_feedback

    def trace_suppression(context, deps) -> bool:
        """Record whether the regular listener recognizes that same native echo."""
        suppressed = original_suppression(context, deps)
        trace.append((context.event, "suppression", suppressed))
        return suppressed

    monkeypatch.setattr(
        state_handlers, "_should_ignore_suppressed_feedback", trace_suppression
    )
    original_dispatch = VerifiedOperationIntent.async_call

    async def trace_dispatch(intent, *args, **kwargs) -> None:
        """Retain the real operation for readiness checks during native feedback."""
        active_intents[intent.slot] = intent
        await original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(VerifiedOperationIntent, "async_call", trace_dispatch)


async def _settle_native_clear(
    *,
    call: Any,
    runtime: Any,
    entity_ids: dict[str, str],
    settle_slot: int,
    readiness_checks: list[bool],
    active_intents: dict[int, VerifiedOperationIntent],
    poll: Any,
) -> None:
    """Let native empty occupancy become unconfirmed and then read back normally."""
    if call.data["entity_id"] != entity_ids["switch.code_slots:8.enabled"]:
        return
    if call.service != ("turn_off" if settle_slot == 8 else "turn_on"):
        return
    if settle_slot == 9:
        await runtime.entities[
            entity_ids["switch.code_slots:9.enabled"]
        ].async_turn_off()
    await runtime.manager.hass.async_block_till_done()
    readiness_checks.append(await active_intents[8].async_is_current())
    await poll()
    readiness_checks.append(await active_intents[8].async_is_current())


async def _assert_third_booking_continuity(
    *,
    coordinator: RentalControlCoordinator,
    runtime: Any,
    entity_ids: dict[str, str],
    now: datetime,
    calendar: list[CalendarEvent],
    trace: list[tuple[Any, ...]],
    readiness_checks: list[bool],
    settle_slot: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify clear/readback and fill events preserve only the valid identity."""
    hass = coordinator.hass
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    before_generation = lifecycle.generation
    previous_states = {
        key: state.state if (state := hass.states.get(value)) is not None else None
        for key, value in entity_ids.items()
        if any(f"code_slots:{number}." in key for number in (6, 7))
    }
    trace.clear()
    third = CalendarEvent(
        start=now + timedelta(days=6),
        end=now + timedelta(days=9),
        summary="Reserved: Third Synthetic Guest",
        uid="third-synthetic",
    )
    calendar = [*calendar, third]
    monkeypatch.setattr(
        coordinator, "_async_fetch_calendar", AsyncMock(return_value=calendar)
    )
    caplog.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert lifecycle.generation == before_generation, [
        (record[0].data["entity_id"], record[4], record[2:4])
        for record in trace
        if record[1] == "lifecycle" and record[2] != record[3]
    ]
    assert runtime.lock.code_slots[8].pin
    assert readiness_checks == [settle_slot != 8, True]
    assert "Stale set token" not in caplog.text
    assert "Set confirmed for slot 8" in caplog.text
    assert {
        key: state.state
        if (state := hass.states.get(entity_ids[key])) is not None
        else None
        for key in previous_states
    } == previous_states
    pin_id = entity_ids[f"text.code_slots:{settle_slot}.pin"]
    pin_events = [
        record[0]
        for record in trace
        if record[1] == "lifecycle" and record[0].data["entity_id"] == pin_id
    ]
    assert any(
        event.data["old_state"].state == event.data["new_state"].state
        and event.data["old_state"].attributes["in_use"] is False
        and event.data["new_state"].attributes["in_use"] is None
        for event in pin_events
    )
    assert any(
        event.data["old_state"].attributes["in_use"] is None
        and event.data["new_state"].attributes["in_use"] is False
        for event in pin_events
    )
    own_pin_id = entity_ids["text.code_slots:8.pin"]
    own_echoes = [
        record[0]
        for record in trace
        if record[1] == "lifecycle"
        and record[0].data["entity_id"] == own_pin_id
        and record[0].data["old_state"].state in {"", "unknown"}
        and record[0].data["new_state"].state == runtime.lock.code_slots[8].pin
    ]
    assert own_echoes
    for event in own_echoes:
        stages = [record[1] for record in trace if record[0] is event]
        assert stages.count("lifecycle") == 1
        assert [stage for stage in stages if stage != "lifecycle"] == [
            "feedback_start",
            "suppression",
            "feedback_end",
        ]
        records = {record[1]: record for record in trace if record[0] is event}
        assert records["suppression"][2] is True
        assert records["feedback_start"][2] == records["feedback_end"][2]
        assert records["lifecycle"][2] == records["lifecycle"][3] == before_generation
    await coordinator._run_reconciliation(calendar)
    plan = coordinator.latest_plan
    assert plan is not None
    assert set(plan.selected.values()) == {6, 7, 8}
    assert {res.code_provenance for res in coordinator._latest_res_by_key.values()} == {
        "generated"
    }


@pytest.mark.parametrize(
    ("manual_edit", "settle_slot"),
    ((False, 8), (False, 9), (True, 8)),
    ids=("own-slot-readback", "other-slot-readback", "real-edit"),
)
async def test_booking_pipeline_with_packaged_controls_and_feedback(
    hass,
    tmp_path: Path,
    mock_config_entry,
    monkeypatch,
    caplog,
    manual_edit: bool,
    settle_slot: int,
) -> None:
    """Three bookings keep identity continuity through native empty-slot readback."""
    trace: list[tuple[Any, ...]] = []
    active_intents: dict[int, VerifiedOperationIntent] = {}
    _install_native_event_trace(monkeypatch, trace, active_intents)
    readiness_checks: list[bool] = []
    previous, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        KEYMASTER_BASELINE,
        native_empty_text=True,
        real_keymaster_runtime=True,
        empty_registry=True,
        start_slot=6,
        slot_count=5,
        native_controls=True,
    )
    entry = previous.config_entry
    hass.config_entries.async_update_entry(
        entry,
        data={
            **mock_config_entry.data,
            **entry.data,
            "start_slot": 6,
            "max_events": 5,
            "timezone": "UTC",
            "honor_event_times": True,
        },
    )
    km_entry = hass.config_entries.async_get_entry(_KM_ENTRY_ID)
    hass.config_entries.async_update_entry(
        km_entry, data={**km_entry.data, "lockname": "Consumer Door"}
    )
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    coordinator = RentalControlCoordinator(hass, entry)
    hass.data[DOMAIN][_RC_ENTRY_ID]["coordinator"] = coordinator
    request_refresh = coordinator.async_request_refresh
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    hass.data[DOMAIN][_RC_ENTRY_ID][UNSUB_LISTENERS] = []
    start_keymaster_lifecycle(
        hass,
        entry,
        coordinator,
        on_resolved=keymaster_feedback_listener.lifecycle_listener_callback(
            hass, entry, coordinator
        ),
    )
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    device: dict[int, str] = {}

    async def write(number, code, **_kwargs) -> bool:
        """Store real provider writes while native notifications remain active."""
        device[number] = code
        await asyncio.sleep(0)
        return True

    async def clear(number) -> bool:
        """Clear the physical fake device through the real KM control."""
        device.pop(number, None)
        await asyncio.sleep(0)
        return True

    runtime.lock.provider.async_set_usercode = write
    runtime.lock.provider.async_clear_usercode = clear

    async def poll(numbers=range(6, 11)) -> None:
        """Publish verified physical readback through packaged KM synchronization."""
        await runtime.manager._update_code_slots(
            kmlock=runtime.lock,
            usercodes=[
                runtime.code_slot(
                    slot_num=number, code=device.get(number), in_use=number in device
                )
                for number in numbers
            ],
        )
        runtime.manager.async_schedule_keymaster_notifications([_KM_ENTRY_ID])
        await hass.async_block_till_done()

    enabled_feedback_done = asyncio.Event()
    manual_feedback_done = asyncio.Event()
    manual_code = "9955"

    async def handle(call) -> None:
        """Dispatch every service to its real packaged HA entity."""
        nonlocal manual_code
        target = runtime.entities[call.data["entity_id"]]
        if call.domain in {"text", "datetime"}:
            await target.async_set_value(
                call.data["value"] if call.domain == "text" else call.data["datetime"]
            )
        else:
            await getattr(target, f"async_{call.service}")()
        await _settle_native_clear(
            call=call,
            runtime=runtime,
            entity_ids=entity_ids,
            settle_slot=settle_slot,
            readiness_checks=readiness_checks,
            active_intents=active_intents,
            poll=poll,
        )
        if (
            target.entity_id == entity_ids["switch.code_slots:7.enabled"]
            and call.service == "turn_on"
        ):
            # A service response may arrive after its native state notifications.
            await asyncio.wait_for(enabled_feedback_done.wait(), timeout=5)
            if manual_edit:
                used_codes = {
                    res.slot_code
                    for other in lockless
                    for res in other._latest_res_by_key.values()
                } | {slot.pin for slot in runtime.lock.code_slots.values()}
                manual_code = next(
                    str(code)
                    for code in range(9000, 10000)
                    if str(code) not in used_codes
                )
                await runtime.text_entities[
                    entity_ids["text.code_slots:7.pin"]
                ].async_set_value(manual_code)
                await asyncio.wait_for(manual_feedback_done.wait(), timeout=5)

    for domain, service in (
        ("text", "set_value"),
        ("datetime", "set_value"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, handle)

    async def feedback(_hass, _entry, event) -> None:
        """Use the production RC feedback listener for every managed capability."""
        generation = coordinator.event_overrides.get_feedback_generation(8)
        trace.append((event, "feedback_start", generation))
        await util.handle_state_change(hass, entry, event)
        trace.append(
            (
                event,
                "feedback_end",
                coordinator.event_overrides.get_feedback_generation(8),
            )
        )
        if (
            event.data["entity_id"] == entity_ids["switch.code_slots:7.enabled"]
            and event.data["new_state"].state == "on"
        ):
            enabled_feedback_done.set()
        if (
            event.data["entity_id"] == entity_ids["text.code_slots:7.pin"]
            and event.data["new_state"].state == manual_code
        ):
            manual_feedback_done.set()

    monkeypatch.setattr(keymaster_feedback_listener, "handle_state_change", feedback)
    try:
        await poll()
        assert [slot.status.value for slot in coordinator._observe_managed_slots()] == [
            "free",
            "free",
            "free",
            "free",
            "free",
        ]
        now = datetime.now(UTC).replace(microsecond=0)
        first = CalendarEvent(
            start=now - timedelta(days=1),
            end=now + timedelta(days=1),
            summary="Reserved: First Synthetic Guest",
            uid="first-synthetic",
        )
        second = CalendarEvent(
            start=now + timedelta(days=2),
            end=now + timedelta(days=5),
            summary="Reserved: Second Synthetic Guest",
            uid="second-synthetic",
        )
        await coordinator._run_reconciliation([first])
        await poll()
        assert 6 in device
        first_code = device[6]
        first_plan = coordinator.latest_plan
        assert first_plan is not None
        first_identity = next(iter(first_plan.selected))
        assert first_plan.selected[first_identity] == 6
        first_states = {
            key: hass.states.get(entity_id).state
            for key, entity_id in entity_ids.items()
            if "code_slots:6." in key
        }
        lockless = []
        for index in range(5):
            other_entry = MockConfigEntry(
                domain=DOMAIN,
                unique_id=f"parallel-{index}",
                data=dict(mock_config_entry.data),
            )
            other_entry.add_to_hass(hass)
            other = RentalControlCoordinator(hass, other_entry)
            hass.data[DOMAIN][other_entry.entry_id] = {"coordinator": other}
            lockless.append(other)
        await asyncio.gather(
            *(other._run_lockless_allocation([second]) for other in lockless)
        )
        caplog.clear()
        enabled_feedback_done.clear()
        monkeypatch.setattr(coordinator, "async_request_refresh", request_refresh)
        monkeypatch.setattr(
            coordinator,
            "_async_fetch_calendar",
            AsyncMock(return_value=[first, second]),
        )
        await asyncio.gather(
            coordinator.async_refresh(),
            *(other._run_lockless_allocation([second]) for other in lockless),
        )
        await poll()
        assert device[6] == first_code
        assert runtime.lock.code_slots[7].pin
        plan = coordinator.latest_plan
        assert plan is not None
        assert plan.selected[first_identity] == 6
        assert set(plan.selected.values()) == {6, 7}
        assert {
            key: hass.states.get(entity_ids[key]).state for key in first_states
        } == first_states
        if manual_edit:
            assert "Stale set token for slot 7" in caplog.text
            assert "(reason=slot_code_changed)" in caplog.text
            assert all(
                manual_code not in record.getMessage()
                for record in caplog.records
                if record.name.startswith("custom_components.rental_control")
            )
            assert coordinator.event_overrides.overrides[7]["slot_code"] == manual_code
        else:
            assert "Stale set token" not in caplog.text
            assert "Set confirmed for slot 7" in caplog.text
        assert store.authorization_state is ProtectionAuthorizationState.READY
        await coordinator._run_reconciliation([first, second])
        reservations = list(coordinator._latest_res_by_key.values())
        assert len(reservations) == 2
        if manual_edit:
            second_reservation = next(
                res for res in reservations if res.identity_key != first_identity
            )
            assert second_reservation.slot_code == manual_code
            assert second_reservation.code_provenance == "manual_observed"
            assert second_reservation.code_source == "adopted"
        else:
            assert {res.code_provenance for res in reservations} == {"generated"}
            assert {res.code_source for res in reservations} == {
                "allocated",
                "collision_resolved",
            }
            await _assert_third_booking_continuity(
                coordinator=coordinator,
                runtime=runtime,
                entity_ids=entity_ids,
                now=now,
                calendar=[first, second],
                trace=trace,
                readiness_checks=readiness_checks,
                settle_slot=settle_slot,
                monkeypatch=monkeypatch,
                caplog=caplog,
            )
    finally:
        stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
        reset_startup_readability_watcher(hass, _RC_ENTRY_ID)
        for unsubscribe in hass.data[DOMAIN][_RC_ENTRY_ID][UNSUB_LISTENERS]:
            unsubscribe()
        await coordinator.async_shutdown()
        await runtime.manager.async_shutdown()


@pytest.mark.parametrize("interleave", (False, True))
async def test_booking_into_vacant_slot_with_live_keymaster_feedback(
    hass, tmp_path: Path, mock_config_entry, monkeypatch, caplog, interleave: bool
) -> None:
    """A new booking remains allocated after its correctly targeted slot write."""
    previous, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        KEYMASTER_BASELINE,
        native_empty_text=True,
        real_keymaster_runtime=True,
        empty_registry=True,
    )
    entry = previous.config_entry
    hass.config_entries.async_update_entry(
        entry,
        data={
            **mock_config_entry.data,
            **entry.data,
            "start_slot": _SLOT,
            "max_events": 1,
            "timezone": "UTC",
            "honor_event_times": True,
        },
    )
    km_entry = hass.config_entries.async_get_entry(_KM_ENTRY_ID)
    hass.config_entries.async_update_entry(
        km_entry, data={**km_entry.data, "lockname": "Consumer Door"}
    )
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    coordinator = RentalControlCoordinator(hass, entry)
    hass.data[DOMAIN][_RC_ENTRY_ID]["coordinator"] = coordinator
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    start_keymaster_lifecycle(hass, entry, coordinator)
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    slot = runtime.lock.code_slots[_SLOT]
    slot.lock_in_use = False
    slot.pin_unreadable = False
    runtime.coordinator.async_set_updated_data({})
    runtime.lock.provider.async_set_usercode = AsyncMock(return_value=True)
    runtime.lock.provider.async_get_usercodes = AsyncMock(return_value=[])
    runtime.lock.provider.async_validate_pin = AsyncMock(return_value=True)
    for key, entity_id in entity_ids.items():
        if key.startswith("datetime."):
            hass.states.async_set(entity_id, "unknown")
    await hass.async_block_till_done()
    assert coordinator._observe_managed_slots()[0].status.value == "free"

    start = datetime.now(UTC) + timedelta(days=1)
    calendar = [
        CalendarEvent(
            start=start,
            end=start + timedelta(days=3),
            summary="Reserved: Synthetic Guest",
            uid="synthetic-booking",
        )
    ]
    lockless = []
    for index in range(5):
        lockless_entry = MockConfigEntry(
            domain=DOMAIN,
            entry_id=f"synthetic-lockless-{index}",
            unique_id=f"synthetic-lockless-{index}",
            data=dict(mock_config_entry.data),
        )
        lockless_entry.add_to_hass(hass)
        other = RentalControlCoordinator(hass, lockless_entry)
        hass.data[DOMAIN][lockless_entry.entry_id] = {"coordinator": other}
        lockless.append(other)
    calls = []
    interleaved = False

    async def handle(call) -> None:
        """Dispatch packaged text setters; echo remaining HA controls."""
        nonlocal interleaved
        entity_id = call.data["entity_id"]
        calls.append((call.domain, entity_id))
        if call.domain == "text":
            await runtime.text_entities[entity_id].async_set_value(call.data["value"])
        elif call.domain == "datetime":
            hass.states.async_set(entity_id, call.data["datetime"].isoformat())
        else:
            hass.states.async_set(
                entity_id, "on" if call.service == "turn_on" else "off"
            )
            if (
                interleave
                and not interleaved
                and call.service == "turn_on"
                and entity_id == entity_ids[f"switch.code_slots:{_SLOT}.enabled"]
            ):
                interleaved = True
                await asyncio.gather(
                    *(other._run_lockless_allocation(calendar) for other in lockless)
                )
                await coordinator._run_reconciliation(calendar)

    for domain, service in (
        ("text", "set_value"),
        ("datetime", "set_value"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, handle)

    async def settle(_delay: float) -> None:
        """Let asynchronous state callbacks run without production delays."""
        await asyncio.sleep(0)

    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util, "_keymaster_deps", lambda: replace(original_deps(), sleep=settle)
    )
    original_state_deps = util._state_deps()
    monkeypatch.setattr(
        util, "_state_deps", lambda: replace(original_state_deps, sleep=settle)
    )

    async def feedback(event) -> None:
        """Route native state events through the production feedback handler."""
        await util.handle_state_change(hass, entry, event)

    unsub = async_track_state_change_event(hass, list(entity_ids.values()), feedback)
    try:
        await coordinator._run_reconciliation(calendar)
        await hass.async_block_till_done()
        assert calls
        assert slot.pin
        assert store.authorization_state is ProtectionAuthorizationState.READY, (
            store.last_result
        )
        assert coordinator.latest_plan is not None
        assert list(coordinator.latest_plan.selected.values()) == [_SLOT]
        assert ("Stale set token" in caplog.text) is interleave
        if interleave:
            assert "(reason=assignment_changed)" in caplog.text
        loaded = store.loaded_result
        original_owner = next(
            owner.copy()
            for record in loaded.data["ledger"]["records"]
            for owner in record["owners"]
            if owner["entry_id"] == _RC_ENTRY_ID
        )
        original_fences = list(loaded.data["pending_fences"])
        await coordinator._run_reconciliation(calendar)
        await hass.async_block_till_done()
        assert store.authorization_state is ProtectionAuthorizationState.READY, (
            store.last_result
        )
        assert all(
            reservation.slot_code
            for reservation in coordinator._latest_res_by_key.values()
        )
        assert hass.data[DOMAIN][ALLOCATOR]._registry.records
        loaded = store.loaded_result
        observed_owner = next(
            owner
            for record in loaded.data["ledger"]["records"]
            for owner in record["owners"]
            if owner["entry_id"] == _RC_ENTRY_ID
        )
        assert observed_owner["origin"] == original_owner["origin"] == "preferred"
        assert observed_owner["first_seen"] == original_owner["first_seen"]
        assert observed_owner["lock_observed"]
        assert loaded.data["pending_fences"] == original_fences
        await asyncio.gather(
            *(other._run_lockless_allocation(calendar) for other in lockless)
        )
        assert store.authorization_state is ProtectionAuthorizationState.READY
        for other in lockless:
            assert len(other._latest_res_by_key) == 1
            assert all(
                reservation.slot_code
                for reservation in other._latest_res_by_key.values()
            )
    finally:
        unsub()
        await runtime.manager.async_shutdown()


@dataclass(slots=True)
class _ReissueCommands:
    """Dispatch packaged controls and record rotation-specific commands."""

    runtime: Any
    coordinator: RentalControlCoordinator
    pin_entity: str
    enabled_entity: str
    schedule_entities: tuple[str, str, str]
    preferred: str
    identity: str = ""
    reject_pin: bool = False
    reject_enable: bool = False
    enabled_with: list[tuple[str | None, ...]] = field(default_factory=list)
    pin_writes: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    async def handle(self, call: ServiceCall) -> None:
        """Dispatch a native command or simulate the selected service refusal."""
        entity = self.runtime.entities[call.data["entity_id"]]
        if entity.entity_id == self.enabled_entity and call.service == "turn_on":
            self.enabled_with.append(
                tuple(
                    state.state
                    if (state := self.coordinator.hass.states.get(address)) is not None
                    else None
                    for address in self.schedule_entities
                )
            )
            if self.reject_enable:
                raise HomeAssistantError("Synthetic slot enable refused")
        if entity.entity_id == self.pin_entity and call.data["value"] == self.preferred:
            self.pin_writes.append(
                (
                    call.data["value"],
                    self.runtime.lock.code_slots[_SLOT].pin,
                    self.coordinator.get_slot_code(self.identity),
                )
            )
            if self.reject_pin:
                raise HomeAssistantError("Synthetic PIN write refused")
        if call.domain in {"text", "datetime"}:
            await entity.async_set_value(
                call.data["value"] if call.domain == "text" else call.data["datetime"]
            )
        else:
            await getattr(entity, f"async_{call.service}")()


@pytest.mark.parametrize(
    "first_attempt",
    ("commit", "refuse", "busy", "observed_alias", "alias_refuse", "disabled"),
)
async def test_force_reissue_rotates_verified_booking_after_generator_switch(
    hass, tmp_path: Path, mock_config_entry, monkeypatch, caplog, first_attempt: str
) -> None:
    """Only explicit reissue replaces an upcoming stay's observed PIN."""
    previous, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        KEYMASTER_BASELINE,
        native_empty_text=True,
        real_keymaster_runtime=True,
        empty_registry=True,
        native_controls=True,
    )
    entry = previous.config_entry
    hass.config_entries.async_update_entry(
        entry,
        data={
            **mock_config_entry.data,
            **entry.data,
            "timezone": "UTC",
            "honor_event_times": True,
            "code_generation": "date_based",
            "should_update_code": False,
            **mock_config_entry.options,
        },
    )
    km_entry = hass.config_entries.async_get_entry(_KM_ENTRY_ID)
    hass.config_entries.async_update_entry(
        km_entry, data={**km_entry.data, "lockname": "Consumer Door"}
    )
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    coordinator = RentalControlCoordinator(hass, entry)
    hass.data[DOMAIN][_RC_ENTRY_ID]["coordinator"] = coordinator
    start_keymaster_lifecycle(hass, entry, coordinator)
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    slot = runtime.lock.code_slots[_SLOT]
    slot.lock_in_use = False
    slot.pin_unreadable = False
    runtime.coordinator.async_set_updated_data({})
    runtime.lock.provider.async_set_usercode = AsyncMock(return_value=True)
    runtime.lock.provider.async_get_usercodes = AsyncMock(return_value=[])
    runtime.lock.provider.async_validate_pin = AsyncMock(return_value=True)
    preferred = "8765"
    commands = _ReissueCommands(
        runtime,
        coordinator,
        entity_ids[f"text.code_slots:{_SLOT}.pin"],
        entity_ids[f"switch.code_slots:{_SLOT}.enabled"],
        (
            entity_ids[f"switch.code_slots:{_SLOT}.accesslimit_date_range_enabled"],
            entity_ids[f"datetime.code_slots:{_SLOT}.accesslimit_date_range_start"],
            entity_ids[f"datetime.code_slots:{_SLOT}.accesslimit_date_range_end"],
        ),
        preferred,
    )
    pin_writes = commands.pin_writes

    for domain, service in (
        ("text", "set_value"),
        ("datetime", "set_value"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, commands.handle)

    start = datetime.now(UTC).replace(microsecond=0) + timedelta(days=14)
    calendar = [
        CalendarEvent(
            start=start,
            end=start + timedelta(days=3),
            summary="Reserved: Synthetic Guest",
            uid="synthetic-reissue",
            description=f"Phone Number (Last 4 Digits): {preferred}",
        )
    ]

    monkeypatch.setattr(
        coordinator, "_async_fetch_calendar", AsyncMock(return_value=calendar)
    )
    monkeypatch.setattr(coordinator, "async_request_refresh", coordinator.async_refresh)
    create_notification = Mock()
    dismiss_notification = Mock()
    monkeypatch.setattr(util, "pn_create", create_notification)
    monkeypatch.setattr(util, "pn_dismiss", dismiss_notification)
    register_force_reissue_service(hass)
    try:
        await hass.async_block_till_done()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.latest_plan is not None, caplog.text
        identity = next(iter(coordinator.latest_plan.selected))
        commands.identity = identity
        old_code = slot.pin
        assert old_code and old_code != preferred
        primary_code = old_code
        assert coordinator.get_slot_code(identity) == old_code
        assert store.loaded_result.data["pending_fences"]
        allocator = hass.data[DOMAIN][ALLOCATOR]
        assert allocator._registry.code_for_identity(identity) == old_code

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "code_generation": "last_four"}
        )
        await coordinator.update_config(entry.data)
        reservation = coordinator._latest_res_by_key[identity]
        assert reservation.code_provenance == "manual_observed"
        assert coordinator.get_slot_code(identity) == slot.pin == old_code
        assert not pin_writes

        alias_rotation = first_attempt in {"observed_alias", "alias_refuse"}
        if alias_rotation:
            old_code = "9955" if primary_code != "9955" else "9956"
            await runtime.text_entities[
                entity_ids[f"text.code_slots:{_SLOT}.pin"]
            ].async_set_value(old_code)
            await hass.async_block_till_done()
            await coordinator.async_refresh()
            reservation = coordinator._latest_res_by_key[identity]
            assert coordinator.get_slot_code(identity) == slot.pin == old_code
            assert allocator._registry.code_for_identity(identity) == primary_code
            alias_key = f"{identity}:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
            assert allocator._registry.code_for_identity(alias_key) == old_code

        sensor = "sensor.synthetic_reissue"
        hass.states.async_set(
            sensor,
            "Synthetic Guest",
            {
                "slot_name": reservation.slot_name,
                "start": reservation.start.isoformat(),
                "end": reservation.end.isoformat(),
                "slot_number": _SLOT,
            },
        )
        hold_key = forced_release_hold_key(identity, _RC_ENTRY_ID, _KM_ENTRY_ID, _SLOT)
        refused = first_attempt in {"refuse", "alias_refuse"}
        if refused:
            resolve_fences = registry_snapshot.resolve_released_owner_fences

            def drop_rotation_fence(before, after, **kwargs) -> None:
                """Exercise the real validator with missing rotation proof."""
                resolve_fences(before, after, **kwargs)
                key = hold_key if alias_rotation else identity
                old_refs = ledger_allocation_references(before, _RC_ENTRY_ID, key)
                new_refs = ledger_allocation_references(after, _RC_ENTRY_ID, key)
                if new_refs is not None and old_refs != new_refs:
                    after["pending_fences"] = [
                        fence
                        for fence in after["pending_fences"]
                        if fence["owner_ref"] != new_refs[0]
                    ]

            monkeypatch.setattr(
                registry_snapshot,
                "resolve_released_owner_fences",
                drop_rotation_fence,
            )
        commands.reject_pin = first_attempt in {"commit", "observed_alias"}
        expected_schedule = (
            "on",
            reservation.buffered_start.isoformat(),
            reservation.buffered_end.isoformat(),
        )
        if first_attempt == "disabled":
            slot.enabled = False
            runtime.coordinator.async_set_updated_data({})
            date_limits, start_entity, end_entity = commands.schedule_entities
            await runtime.entities[date_limits].async_turn_off()
            await runtime.entities[end_entity].async_set_value(
                reservation.buffered_end + timedelta(days=1)
            )
            await runtime.entities[start_entity].async_set_value(
                reservation.buffered_start - timedelta(days=1)
            )
            await hass.async_block_till_done()
            assert hass.states.is_state(commands.enabled_entity, "off")
            assert hass.states.is_state(date_limits, "off")
            commands.reject_enable = True
            commands.enabled_with.clear()
        before = store.loaded_result

        async def service_call() -> dict[str, Any]:
            """Invoke the registered service and return its actual HA response."""
            result = await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_REISSUE,
                {"entity_id": sensor},
                blocking=True,
                return_response=True,
            )
            assert result is not None
            return dict(result)

        if first_attempt == "busy":
            async with async_keymaster_slot_operation(hass, _KM_ENTRY_ID, _SLOT):
                result = await asyncio.create_task(service_call())
            assert result["status"] == "accepted"
            assert result["replaced_disposition"] == "accepted"
            assert result["replacement_code_ref"] is None
            assert reissue.pending_reissues(coordinator)[identity].suppress_pending
            assert allocator._registry.code_for_identity(identity) == old_code
            assert coordinator.get_slot_code(identity) == slot.pin == old_code
            assert not pin_writes
            await coordinator.async_refresh()
            assert coordinator.get_slot_code(identity) == slot.pin == preferred
            assert pin_writes == [(preferred, old_code, old_code)]
            return

        result = await service_call()
        assert result is not None
        if refused:
            assert result == {
                "status": "refused",
                "reason": "protective_unknown",
                "dry_run": False,
            }
            assert "snapshot_transition_invalid" in caplog.text
            assert store.loaded_result == before
            assert allocator._registry.code_for_identity(identity) == primary_code
            assert allocator._registry.code_for_identity(hold_key) is None
            assert coordinator.get_slot_code(identity) == slot.pin == old_code
            assert not pin_writes
            assert not reissue.pending_reissues(coordinator)
            assert not reissue.completed_reissues(coordinator)
            return

        assert result["status"] == "accepted", result
        assert result["origin"] == "preferred", result
        assert result["replaced_disposition"] == "held_pending_release"
        assert allocator._registry.code_for_identity(identity) == preferred
        assert allocator._registry.code_for_identity(hold_key) == old_code
        assert coordinator.get_slot_code(identity) == slot.pin == old_code
        if first_attempt == "disabled":
            assert not slot.enabled
            assert commands.enabled_with == [expected_schedule]
            assert not pin_writes
        else:
            assert pin_writes == [(preferred, old_code, old_code)]
        if first_attempt == "commit":
            for _ in range(DEFAULT_MAX_RETRY_CYCLES - 1):
                await coordinator.async_refresh()
                assert coordinator.get_slot_code(identity) == slot.pin == old_code
            assert len(pin_writes) == DEFAULT_MAX_RETRY_CYCLES
            create_notification.assert_called_once()
            assert (
                create_notification.call_args.kwargs["notification_id"]
                == f"rental_control_slot_{_SLOT}_failure"
            )

        commands.reject_pin = False
        commands.reject_enable = False
        prior_pin_writes = list(pin_writes)
        await coordinator.async_refresh()
        assert coordinator.latest_plan.selected == {identity: _SLOT}
        assert coordinator.get_slot_code(identity) == slot.pin == preferred
        assert pin_writes == [*prior_pin_writes, (preferred, old_code, old_code)]
        assert slot.enabled
        if first_attempt == "disabled":
            assert commands.enabled_with == [expected_schedule, expected_schedule]
        if first_attempt == "commit":
            dismiss_notification.assert_called_once_with(
                hass, notification_id=f"rental_control_slot_{_SLOT}_failure"
            )
            assert not coordinator.event_overrides._retry_counts[_SLOT]
        assert allocator._registry.code_for_identity(hold_key) == old_code
        await coordinator.async_refresh()
        assert allocator._registry.code_for_identity(hold_key) is None
        assert (
            reissue.completed_reissues(coordinator)[identity].disposition == "released"
        )
    finally:
        stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
        await coordinator.async_shutdown()
        await runtime.manager.async_shutdown()


async def test_restart_reverifies_unchanged_files_after_rejected_provenance(
    hass, tmp_path: Path
) -> None:
    """A rejected origin mutation latches RAM, not the valid durable snapshot."""
    storage = tmp_path / ".storage"
    _coordinator, store, _entity_ids = await _setup_verified_consumer(hass, storage)
    loaded = store.loaded_result
    data = copy.deepcopy(loaded.data)
    data["transaction_id"] = secrets.token_hex(16)
    data["generation"] += 1
    data["ledger"]["records"][0]["owners"][0]["origin"] = "preferred"
    files = ("rental_control.code_registry", "rental_control.code_registry_protection")
    before = {name: (storage / name).read_bytes() for name in files}

    rejected = await store.async_commit(
        {
            "version": 2,
            "minor_version": 1,
            "key": "rental_control.code_registry",
            "data": data,
        }
    )

    assert rejected.failure_code == "snapshot_transition_invalid"
    assert store.authorization_state is ProtectionAuthorizationState.PROTECTIVE_UNKNOWN
    assert not await store.async_wait_for_commit_completion()
    assert {name: (storage / name).read_bytes() for name in files} == before
    restarted = ProtectedRegistryStore(hass, asyncio.Lock(), storage_dir=storage)
    recovered = await restarted.async_load()
    assert recovered.state is ProtectionLoadState.VALID_V2
    assert recovered.data == loaded.data
    assert restarted.authorization_state is ProtectionAuthorizationState.READY
