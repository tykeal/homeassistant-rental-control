# SPDX-FileCopyrightText: 2026 ningchoi-ops <240030532+ningchoi-ops@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Exercise guest names against Home Assistant storage and calendar sensors."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import MagicMock

from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.rental_control.guest_names import GuestNames
from custom_components.rental_control.guest_names import reservation_key
from custom_components.rental_control.sensors.calsensor import RentalControlCalSensor

from tests.fixtures.stubs import stub_method
from tests.unit.test_sensors import _make_coordinator


def _stay(uid: str | None, description: str = "") -> CalendarEvent:
    """Create an anonymous calendar entry like those in Airbnb feeds."""
    start = datetime.now(UTC) + timedelta(days=1)
    return CalendarEvent(
        start=start,
        end=start + timedelta(days=3),
        uid=uid,
        summary="Reserved",
        description=description,
    )


async def test_guest_name_follows_stay(hass: HomeAssistant) -> None:
    """The name moves with the UID and clearing it restores the parsed name."""
    stay = _stay(
        "abc", "Reservation: https://airbnb.com/hosting/HM2D3NNRJW\nGuest Name: Sam"
    )
    other = _stay("xyz")
    coordinator = _make_coordinator(data=[stay, other])
    names = coordinator.guest_names = GuestNames(hass, "calendar")
    await names.async_sync(coordinator.data)
    sensors = [RentalControlCalSensor(hass, coordinator, "", i) for i in range(2)]
    for sensor in sensors:
        stub_method(sensor, "async_write_ha_state", MagicMock())
        sensor._handle_coordinator_update()
    first, second = sensors
    assert first.extra_state_attributes["guest_name"] == "Sam"
    await first.async_set_guest_name("HM2D3NNRJW", " Alex ")
    assert first.extra_state_attributes["guest_name"] == "Alex"
    assert first.extra_state_attributes["summary"] == "Reserved"
    coordinator.data = [other, stay]
    for sensor in sensors:
        sensor._handle_coordinator_update()
    assert first.extra_state_attributes["guest_name"] == "Reserved"
    assert second.extra_state_attributes["guest_name"] == "Alex"
    with pytest.raises(ServiceValidationError):
        await first.async_set_guest_name("abc", "Wrong stay")
    await second.async_set_guest_name("abc", "")
    assert second.extra_state_attributes["guest_name"] == "Sam"
    coordinator.data = []
    second._handle_coordinator_update()
    assert second.extra_state_attributes["guest_name"] is None
    with pytest.raises(ServiceValidationError):
        await second.async_set_guest_name("abc", "Gone")


async def test_persistence_isolation_and_pruning(hass: HomeAssistant) -> None:
    """A name survives reload, never crosses entries and expires with the stay."""
    stay = _stay(None, "Booking ID: 12345")
    key = reservation_key(stay)
    names = GuestNames(hass, "a")
    await names.async_sync([stay])
    await names.async_set(stay, "12345", "Lee")
    other = GuestNames(hass, "b")
    await other.async_sync([stay])
    assert other.lookup(key) is None
    reloaded = GuestNames(hass, "a")
    await reloaded.async_sync([stay])
    assert reloaded.lookup(key) == "Lee"
    await reloaded.async_sync([])
    restored = GuestNames(hass, "a")
    await restored.async_sync([stay])
    assert restored.lookup(key) is None


async def test_ambiguous_or_missing_identity(hass: HomeAssistant) -> None:
    """Never guess based on a duplicate UID, sensor number or summary."""
    names = GuestNames(hass, "test")
    duplicate = _stay("reused")
    anonymous = _stay(None)
    await names.async_sync([duplicate, _stay("reused"), anonymous])
    for event, reference in [(duplicate, "reused"), (anonymous, "Reserved")]:
        with pytest.raises(ServiceValidationError):
            await names.async_set(event, reference, "Alex")
