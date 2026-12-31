# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Tests for buffer config change triggering slot time updates."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.event_overrides import EventOverrides

from tests.fixtures.stubs import stub_method

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


_VERIFIED_SLOT_UPDATE = (
    "custom_components.rental_control.coordinator_helpers."
    "coordinator_config_shell._async_update_verified_buffer_slot"
)


def _make_config_entry(
    buffer_before: int = 0, buffer_after: int = 0
) -> MockConfigEntry:
    """Return a mock config entry with specified buffer values."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Test Rental",
        version=10,
        unique_id="buffer-test-id",
        data={
            "name": "Test Rental",
            "url": "https://example.com/calendar.ics",
            "timezone": "America/New_York",
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 10,
            "keymaster_entry_id": "front_door",
            "max_events": 3,
            "days": 90,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": False,
            "code_buffer_before": buffer_before,
            "code_buffer_after": buffer_after,
        },
        options={
            "refresh_frequency": 5,
        },
        entry_id="buffer_test_entry_id",
    )


def _make_update_config(buffer_before: int = 0, buffer_after: int = 0) -> dict:
    """Return an update config dict with specified buffer values."""
    return {
        "name": "Test Rental",
        "url": "https://example.com/calendar.ics",
        "timezone": "America/New_York",
        "checkin": "16:00",
        "checkout": "11:00",
        "start_slot": 10,
        "keymaster_entry_id": "front_door",
        "max_events": 3,
        "days": 90,
        "verify_ssl": True,
        "ignore_non_reserved": False,
        "honor_event_times": False,
        "refresh_frequency": 5,
        "code_buffer_before": buffer_before,
        "code_buffer_after": buffer_after,
    }


@pytest.fixture
def mock_entry() -> MockConfigEntry:
    """Return a mock config entry with lock and zero buffers."""
    return _make_config_entry(buffer_before=0, buffer_after=0)


async def test_buffer_change_calls_update_buffer_times(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test that update_config calls _async_update_buffer_times on change.

    When code_buffer_before or code_buffer_after change in the options
    flow, _async_update_buffer_times should be invoked.
    """
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    stub_method(coordinator, "async_request_refresh", AsyncMock())

    new_config = _make_update_config(buffer_before=30, buffer_after=60)
    with patch.object(
        coordinator, "_async_update_buffer_times", new_callable=AsyncMock
    ) as mock_buf:
        await coordinator.update_config(new_config)

    mock_buf.assert_awaited_once()


async def test_buffer_no_change_skips_update_buffer_times(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test update_config skips _async_update_buffer_times when unchanged.

    When buffer values remain the same, _async_update_buffer_times
    should not be called.
    """
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    stub_method(coordinator, "async_request_refresh", AsyncMock())

    new_config = _make_update_config(buffer_before=0, buffer_after=0)
    with patch.object(
        coordinator, "_async_update_buffer_times", new_callable=AsyncMock
    ) as mock_buf:
        await coordinator.update_config(new_config)

    mock_buf.assert_not_awaited()


async def test_update_buffer_times_no_assigned_slots(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test _async_update_buffer_times with no assigned slots.

    When all override slots are None, no service calls should be made.
    """
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    coordinator.code_buffer_before = 15
    coordinator.code_buffer_after = 30

    overrides = EventOverrides(10, 3)
    overrides._overrides = {10: None, 11: None, 12: None}
    overrides._ready = True
    coordinator.event_overrides = overrides

    with patch(_VERIFIED_SLOT_UPDATE, new_callable=AsyncMock) as mock_update:
        await coordinator._async_update_buffer_times(0, 0)

    mock_update.assert_not_awaited()


async def test_buffer_update_without_lifecycle_is_inert(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Do not write a datetime without a verified Keymaster lifecycle."""
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    coordinator.code_buffer_before = 30
    coordinator.code_buffer_after = 60
    start_time = datetime(2025, 1, 15, 16, 0, tzinfo=ZoneInfo("America/New_York"))
    end_time = datetime(2025, 1, 20, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    overrides = EventOverrides(10, 3)
    overrides._overrides = {
        10: {
            "slot_name": "Guest A",
            "slot_code": "1234",
            "start_time": start_time,
            "end_time": end_time,
        },
        11: None,
        12: None,
    }
    overrides._ready = True
    coordinator.event_overrides = overrides
    with patch(_VERIFIED_SLOT_UPDATE, new_callable=AsyncMock) as mock_update:
        await coordinator._async_update_buffer_times(0, 0)

    mock_update.assert_not_awaited()
    override = overrides.overrides[10]
    assert override is not None
    assert override["start_time"] == start_time
    assert override["end_time"] == end_time


async def test_update_buffer_times_no_lockname(
    hass: HomeAssistant,
) -> None:
    """Test _async_update_buffer_times returns early with no lockname.

    When no lock is configured, no service calls should be made.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Rental",
        version=10,
        unique_id="buffer-no-lock-id",
        data={
            "name": "Test Rental",
            "url": "https://example.com/calendar.ics",
            "timezone": "America/New_York",
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 10,
            "max_events": 3,
            "days": 90,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": False,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
        },
        options={"refresh_frequency": 5},
        entry_id="buffer_no_lock_entry",
    )
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)
    coordinator.code_buffer_before = 30
    coordinator.code_buffer_after = 60

    assert coordinator.lockname is None

    with patch(_VERIFIED_SLOT_UPDATE, new_callable=AsyncMock) as mock_update:
        await coordinator._async_update_buffer_times(0, 0)

    mock_update.assert_not_awaited()


async def test_update_buffer_times_no_overrides(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test _async_update_buffer_times with event_overrides None.

    When event_overrides is None, no service calls should be made.
    """
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    coordinator.code_buffer_before = 30
    coordinator.code_buffer_after = 60
    coordinator.event_overrides = None

    with patch(_VERIFIED_SLOT_UPDATE, new_callable=AsyncMock) as mock_update:
        await coordinator._async_update_buffer_times(0, 0)

    mock_update.assert_not_awaited()
