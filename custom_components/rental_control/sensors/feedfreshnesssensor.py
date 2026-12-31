# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Diagnostic sensor for calendar feed freshness."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..util import gen_uuid

if TYPE_CHECKING:
    from ..coordinator import RentalControlCoordinator


class FeedFreshnessSensor(CoordinatorEntity["RentalControlCoordinator"], SensorEntity):
    """Expose booking-feed fetch and cache freshness diagnostics."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "feed_freshness"

    def __init__(
        self,
        coordinator: RentalControlCoordinator,
    ) -> None:
        """Initialize the feed freshness diagnostic sensor."""
        super().__init__(coordinator)
        self._unique_id = gen_uuid(f"{coordinator.unique_id} feed freshness")

    @property
    def device_info(self) -> DeviceInfo:
        """Return the integration device."""
        return self.coordinator.device_info

    @property
    def native_value(self) -> datetime | None:
        """Return the last successful fetch timestamp."""
        return self.coordinator.feed_last_successful_fetch

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return feed failure and cached-data diagnostics."""
        return {
            "feed_fetch_failed": self.coordinator.feed_fetch_failed,
            "feed_using_cached_calendar": self.coordinator.feed_using_cached_calendar,
        }

    @property
    def unique_id(self) -> str:
        """Return the sensor unique ID."""
        return self._unique_id

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write state after coordinator data and freshness publish together."""
        self.async_write_ha_state()
