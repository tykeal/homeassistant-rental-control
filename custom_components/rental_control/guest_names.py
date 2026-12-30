# SPDX-FileCopyrightText: 2026 ningchoi-ops <240030532+ningchoi-ops@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Entry-local guest display names, independent of lock slots and codes."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from functools import cached_property

from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .reconciliation import extract_booking_aliases
from .sensors.calsensor_helpers.descriptions import extract_booking_id


def guest_name_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, str]]:
    """Keep guest names private and separate for each calendar."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.guest_names", private=True)


def _booking_codes(event: CalendarEvent) -> set[str]:
    """Return the reservation references already recognized by Rental Control."""
    codes = extract_booking_aliases(event.summary, event.description or "")
    booking_id = extract_booking_id(event.description)
    if booking_id:
        codes.add(booking_id)
    return codes


def reservation_key(event: CalendarEvent) -> str | None:
    """Prefer an iCal UID and never use a sensor index or a guest's name."""
    uid = getattr(event, "uid", None)
    if isinstance(uid, str) and uid.strip():
        return f"uid:{uid.strip()}"
    codes = _booking_codes(event)
    return f"code:{next(iter(codes))}" if len(codes) == 1 else None


class GuestNames:
    """Remember names for unambiguous reservations in the accepted feed."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create storage for one calendar entry."""
        self._hass = hass
        self._entry_id = entry_id
        self._lock = asyncio.Lock()
        self._names: dict[str, str] = {}
        self._active: set[str] = set()
        self._loaded = False

    @cached_property
    def _store(self) -> Store[dict[str, str]]:
        """Open the entry store on the first successful calendar fetch."""
        return guest_name_store(self._hass, self._entry_id)

    def lookup(self, key: str | None) -> str | None:
        """Do not expose names for ambiguous or absent reservations."""
        return self._names.get(key) if key and key in self._active else None

    async def async_sync(self, events: Sequence[CalendarEvent]) -> None:
        """Prune only against a successful calendar refresh, including hidden events."""
        async with self._lock:
            if not self._loaded:
                self._names = await self._store.async_load() or {}
                self._loaded = True
            counts = Counter(reservation_key(event) for event in events)
            self._active = {key for key, count in counts.items() if key and count == 1}
            if missing := self._names.keys() - counts.keys():
                await self._async_save(
                    {k: v for k, v in self._names.items() if k not in missing}
                )

    async def _async_save(self, names: dict[str, str]) -> None:
        """Publish a change only once it is saved."""
        if names != self._names:
            await self._store.async_save(names)
            self._names = names

    async def async_set(
        self, event: CalendarEvent, reservation_code: str, guest_name: str
    ) -> None:
        """Confirm the target still matches the requested stay before writing."""
        key = reservation_key(event)
        code = reservation_code.strip()
        name = guest_name.strip()
        async with self._lock:
            if (
                not key
                or key not in self._active
                or not code
                or (key != f"uid:{code}" and code not in _booking_codes(event))
            ):
                raise ServiceValidationError(
                    "The reservation code or UID must identify the selected stay."
                )
            updated = self._names.copy()
            if name:
                updated[key] = name
            else:
                updated.pop(key, None)
            await self._async_save(updated)
