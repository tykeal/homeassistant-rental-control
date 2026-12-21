# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Coordinator shell mixins for behavior-preserving delegation."""

# mypy: disable-error-code="attr-defined, has-type, var-annotated, misc, no-redef"

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt
from icalendar import Calendar
import x_wr_timezone

from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..const import REQUEST_TIMEOUT
from ..keymaster_runtime import coordinator_keymaster_runtime_enabled
from ..keymaster_runtime import lockless_allocation_allowed
from . import calendar_parsing
from . import door_code_alerts
from . import lock_link
from .coordinator_allocation_shell import CoordinatorAllocationMixin

_LOGGER = logging.getLogger(__name__)


def _verified_link(coordinator: Any) -> bool:
    """Return whether the entry links a Keymaster lock by entry ID.

    A verified entry without event overrides has no usable lock name, so
    it must withhold codes rather than fall back to lockless allocation.
    """
    data = getattr(getattr(coordinator, "config_entry", None), "data", None)
    association = (
        AssociationTuple.from_config(data) if isinstance(data, Mapping) else None
    )
    return association is not None and association.mode is AssociationMode.VERIFIED


class CoordinatorRefreshMixin(CoordinatorAllocationMixin):
    """Provide extracted coordinator shell behavior."""

    feed_last_successful_fetch: datetime | None
    feed_fetch_failed: bool
    feed_using_cached_calendar: bool

    async def _async_get_events_impl(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Get list of upcoming events."""
        _LOGGER.debug("Running RentalControl async_get_events")
        events = []
        cal_data: list[CalendarEvent] | None = self.data
        if cal_data and len(cal_data) > 0:
            for event in cal_data:
                if event.start < end_date and event.end > start_date:
                    events.append(event)
        return events

    async def _async_fetch_calendar(self) -> list[CalendarEvent]:
        """Fetch iCalendar data from URL and parse into events."""
        try:
            session = async_get_clientsession(self.hass, verify_ssl=self.verify_ssl)
            async with asyncio.timeout(REQUEST_TIMEOUT):
                response = await session.get(self.url)
                try:
                    if response.status != 200:
                        raise UpdateFailed(
                            f"Calendar fetch failed (HTTP {response.status})"
                        )
                    text = await response.text()
                finally:
                    response.release()
        except TimeoutError:
            raise UpdateFailed("Calendar fetch timed out") from None
        except UpdateFailed:
            raise
        except Exception:
            raise UpdateFailed("Calendar fetch failed") from None

        try:
            # Some calendars are filled with NULL-bytes that break
            # parsing.  from_ical triggers blocking timezone file I/O
            # so run it in the executor.
            cleaned = text.replace("\x00", "")
            event_list = await self.hass.async_add_executor_job(
                Calendar.from_ical, cleaned
            )

            # Convert non-standard timezone definitions
            if "X-WR-TIMEZONE" in event_list:
                event_list = await self.hass.async_add_executor_job(
                    x_wr_timezone.to_standard, event_list
                )

            start_of_events = dt.start_of_local_day()
            end_of_events = dt.start_of_local_day() + timedelta(days=self.days)

            return await self._ical_parser(event_list, start_of_events, end_of_events)
        except Exception:
            raise UpdateFailed("Calendar parse failed") from None

    def _apply_empty_feed_miss_tracking(
        self,
        new_calendar: list[CalendarEvent],
    ) -> tuple[list[CalendarEvent], bool]:
        """Apply empty-feed retention and return the calendar plus cache state."""
        previous: list[CalendarEvent] | None = self.data
        if (
            previous
            and len(previous) > 0
            and len(new_calendar) == 0
            and self.num_misses < self.max_misses
        ):
            self.num_misses += 1
            _LOGGER.warning(
                "No events found, but %d were previously available. Miss %d of %d",
                len(previous),
                self.num_misses,
                self.max_misses,
            )
            return list(previous), True

        _LOGGER.debug("Found %d calendar events", len(new_calendar))
        self.num_misses = 0
        return new_calendar, False

    def _select_next_event(self, new_calendar: list[CalendarEvent]) -> None:
        """Select the next upcoming event from the published calendar."""
        self.event = None
        for event in new_calendar:
            if event.end > dt.now():
                _LOGGER.debug("Found the next upcoming calendar event")
                self.event = event
                break

    async def _run_calendar_reconciliation(
        self,
        reconciliation_calendar: list[CalendarEvent],
        is_fresh_data: bool,
    ) -> None:
        """Run allocation reconciliation and child lock refresh inputs."""
        self._advance_calendar_misses = is_fresh_data
        door_code_alerts.prune(self)
        try:
            if self.event_overrides and coordinator_keymaster_runtime_enabled(self):
                await self._run_reconciliation(reconciliation_calendar)
            elif not _verified_link(self) and (
                coordinator_keymaster_runtime_enabled(self)
                or lockless_allocation_allowed(self.hass, self.config_entry)
            ):
                await self._run_lockless_allocation(reconciliation_calendar)
        finally:
            self._advance_calendar_misses = False

    async def _async_update_data(self) -> list[CalendarEvent]:
        """Fetch and parse calendar data."""
        _LOGGER.debug("Running Rental Control calendar update")

        if lock_link.lock_link_reconcile_needed(self):
            await lock_link.async_reconcile_lock_link(
                self.hass, self.config_entry, self
            )

        is_fresh_data = True
        staged_last_successful_fetch = self.feed_last_successful_fetch
        staged_fetch_failed = False
        staged_using_cached_calendar = False

        try:
            new_calendar = await self._async_fetch_calendar()
        except UpdateFailed:
            staged_fetch_failed = True
            staged_using_cached_calendar = self.data is not None
            if self.data is not None:
                _LOGGER.warning(
                    "Calendar fetch or parse failed; using cached data (%d events)",
                    len(self.data),
                )
                new_calendar = list(self.data)
                is_fresh_data = False
            else:
                self.feed_last_successful_fetch = staged_last_successful_fetch
                self.feed_fetch_failed = staged_fetch_failed
                self.feed_using_cached_calendar = staged_using_cached_calendar
                raise

        reconciliation_calendar = new_calendar
        if is_fresh_data:
            staged_last_successful_fetch = dt.utcnow()
            staged_fetch_failed = False
            new_calendar, staged_using_cached_calendar = (
                self._apply_empty_feed_miss_tracking(new_calendar)
            )

        self._select_next_event(new_calendar)
        await self._run_calendar_reconciliation(
            reconciliation_calendar,
            is_fresh_data,
        )

        await self.async_save_slot_store()

        self._refresh_child_locks()

        self.feed_last_successful_fetch = staged_last_successful_fetch
        self.feed_fetch_failed = staged_fetch_failed
        self.feed_using_cached_calendar = staged_using_cached_calendar

        return new_calendar

    def _refresh_child_locks(self) -> None:
        """Refresh child lock discovery for the current cycle."""
        if not coordinator_keymaster_runtime_enabled(self) or not self.lockname:
            return
        self._parent_entry_id = self._find_parent_entry_id()
        previous_children = self._child_locknames
        self._child_locknames = self._discover_child_locks()
        if self._child_locknames != previous_children:
            _LOGGER.info(
                "Child lock discovery updated (%d related entries)",
                len(self._child_locknames),
            )

    async def _ical_parser(
        self, calendar: Calendar, from_date: datetime, to_date: datetime
    ) -> list[CalendarEvent]:
        """Return a sorted list of events from a icalendar object."""
        return calendar_parsing.parse_calendar(
            calendar, from_date, to_date, self._calendar_parse_context()
        )
