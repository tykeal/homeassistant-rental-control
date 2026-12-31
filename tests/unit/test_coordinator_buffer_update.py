# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Tests for buffer config change triggering slot time updates."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import ExitStack
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.event_overrides import EventOverrides

from tests.fixtures.stubs import stub_method
from tests.verified_route_fake import FakeVerifiedIntent

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


_CONFIG_SHELL = (
    "custom_components.rental_control.coordinator_helpers.coordinator_config_shell"
)
_VERIFIED_SLOT_UPDATE = f"{_CONFIG_SHELL}._async_update_verified_buffer_slot"
_LIFECYCLE_ACTIVE = f"{_CONFIG_SHELL}.verified_lifecycle_active"


@contextmanager
def _verified_buffer_route(
    service_call: Callable[..., Awaitable[None]],
) -> Iterator[None]:
    """Route verified buffer writes to ``service_call`` through a fake intent."""
    hass = SimpleNamespace(services=SimpleNamespace(async_call=service_call))

    async def _prepare(_coordinator: Any, slot: int, *_args: Any) -> Any:
        """Grant a fake verified intent for the slot."""
        return FakeVerifiedIntent(hass, slot, "front_door")

    with ExitStack() as stack:
        stack.enter_context(patch(_LIFECYCLE_ACTIVE, return_value=True))
        stack.enter_context(
            patch(
                f"{_CONFIG_SHELL}.persisted_owner_identity_for_slot",
                return_value="owner",
            )
        )
        stack.enter_context(patch(f"{_CONFIG_SHELL}.prepare_verified_intent", _prepare))
        stack.enter_context(
            patch(
                f"{_CONFIG_SHELL}._confirm_verified_buffer_window",
                AsyncMock(return_value=True),
            )
        )
        yield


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

    with (
        patch(_LIFECYCLE_ACTIVE, return_value=True),
        patch(_VERIFIED_SLOT_UPDATE, new_callable=AsyncMock) as mock_update,
    ):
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


async def test_verified_buffer_update_reverses_old_buffer(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Reverse the previous buffer before applying the new one.

    Override times mirror Keymaster's already-buffered dates, so applying
    the new buffer directly would double-buffer the access window.
    """
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    coordinator.code_buffer_before = 60
    coordinator.code_buffer_after = 45
    tz = ZoneInfo("America/New_York")
    raw_start = datetime(2025, 3, 10, 16, 0, tzinfo=tz)
    raw_end = datetime(2025, 3, 15, 11, 0, tzinfo=tz)
    overrides = EventOverrides(10, 3)
    overrides._overrides = {
        10: {
            "slot_name": "Guest X",
            "slot_code": "9999",
            "start_time": raw_start - timedelta(minutes=30),
            "end_time": raw_end + timedelta(minutes=30),
        },
        11: None,
        12: None,
    }
    overrides._ready = True
    coordinator.event_overrides = overrides
    written: dict[str, datetime] = {}

    async def record(**kwargs: Any) -> None:
        """Record each datetime written to the lock."""
        written[kwargs["target"]["entity_id"]] = kwargs["service_data"]["datetime"]

    with _verified_buffer_route(record):
        await coordinator._async_update_buffer_times(30, 30)

    new_start = raw_start - timedelta(minutes=60)
    new_end = raw_end + timedelta(minutes=45)
    assert written == {
        "datetime.front_door_code_slot_10_date_range_start": new_start,
        "datetime.front_door_code_slot_10_date_range_end": new_end,
    }
    override = overrides.overrides[10]
    assert override is not None
    assert override["start_time"] == new_start
    assert override["end_time"] == new_end


@pytest.mark.parametrize("concurrent_change", ["reassignment", "manual_date_edit"])
async def test_verified_buffer_update_preserves_concurrent_slot_changes(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
    concurrent_change: str,
) -> None:
    """A completed buffer write cannot overwrite a reassignment or manual edit."""
    mock_entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, mock_entry)
    coordinator.code_buffer_before = 30
    coordinator.code_buffer_after = 60
    tz = ZoneInfo("America/New_York")
    old_start = datetime(2026, 12, 1, 16, 0, tzinfo=tz)
    old_end = datetime(2026, 12, 5, 11, 0, tzinfo=tz)
    new_start = datetime(2027, 1, 10, 16, 0, tzinfo=tz)
    new_end = datetime(2027, 1, 15, 11, 0, tzinfo=tz)
    overrides = EventOverrides(10, 3)
    overrides._overrides = {
        10: {
            "slot_name": "Old guest",
            "slot_code": "1234",
            "start_time": old_start,
            "end_time": old_end,
        },
        11: None,
        12: None,
    }
    overrides._ready = True
    coordinator.event_overrides = overrides
    write_started = asyncio.Event()
    release_write = asyncio.Event()

    async def hold(**_kwargs: Any) -> None:
        """Hold the lock write while the slot changes underneath it."""
        write_started.set()
        await release_write.wait()

    with _verified_buffer_route(hold):
        buffer_update = asyncio.create_task(
            coordinator._async_update_buffer_times(0, 0)
        )
        await write_started.wait()
        if concurrent_change == "reassignment":
            await overrides.async_update(10, "5678", "New guest", new_start, new_end)
        else:
            await overrides.async_update(
                10,
                "1234",
                "Old guest",
                new_start,
                old_end,
                merge_feedback=True,
                feedback_field="start_time",
                feedback_generation=overrides.get_feedback_generation(10),
            )
        release_write.set()
        await buffer_update

    replacement = overrides.overrides[10]
    assert replacement is not None
    reassigned = concurrent_change == "reassignment"
    assert replacement["slot_name"] == ("New guest" if reassigned else "Old guest")
    assert replacement["slot_code"] == ("5678" if reassigned else "1234")
    assert replacement["start_time"] == new_start
    assert replacement["end_time"] == (new_end if reassigned else old_end)
