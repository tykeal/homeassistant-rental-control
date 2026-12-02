# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile bookings through the allocator and packaged Keymaster feedback."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
import secrets
from unittest.mock import AsyncMock

from homeassistant.components.calendar import CalendarEvent
from homeassistant.helpers.event import async_track_state_change_event
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control import util
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.keymaster_lifecycle import (
    start_keymaster_lifecycle,
)
from custom_components.rental_control.keymaster_lifecycle import (
    stop_keymaster_lifecycle,
)

from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import KEYMASTER_TEXT_FIXTURE
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer


@pytest.mark.parametrize("interleave", (False, True))
async def test_booking_into_vacant_slot_with_live_keymaster_feedback(
    hass, tmp_path: Path, mock_config_entry, monkeypatch, caplog, interleave: bool
) -> None:
    """A new booking remains allocated after its correctly targeted slot write."""
    previous, store, entity_ids = await _setup_verified_consumer(
        hass,
        tmp_path / ".storage",
        "v0.8.0",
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
