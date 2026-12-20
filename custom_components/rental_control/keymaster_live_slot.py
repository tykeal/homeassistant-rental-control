# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Defensive probes of Keymaster's private live code slot data.

Keymaster updates its own lock data before it notifies its entities, so
the published states can lag a write, reset or access-window edit. These
probes read that live data and treat any shape they do not recognise as
unconfirmed.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from typing import Any
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_FIELDS: Final = (
    "synced",
    "pin",
    "enabled",
    "active",
    "lock_in_use",
    "pin_unreadable",
    "last_code_set_at",
    "sync_op_started_at",
    "accesslimit_date_range_enabled",
    "accesslimit_date_range_start",
    "accesslimit_date_range_end",
    "accesslimit_count_enabled",
    "accesslimit_count",
    "accesslimit_day_of_week_enabled",
)
_BUSY: Final = frozenset({"Adding", "Deleting"})
# Keymaster's post-write grace is 60 seconds; wait well past it.
SETTLE_PERIOD: Final = timedelta(minutes=5)


def live_slot_confirms(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    slot: int,
    code: str,
    settled_before: datetime,
) -> bool:
    """Return whether Keymaster's live data shows ``code`` usable now.

    The slot must be synced, enabled, active and inside its live access
    window, with uses left and no weekday limit, hold ``code``, and the lock's last read must show it in use
    and readable, with no write or sync operation since ``settled_before``.
    """
    live = _live_slot(hass, keymaster_entry_id, slot)
    return (
        live is not None
        and live["synced"] == "Synced"
        and live["pin"] == code
        and live["enabled"] is True
        and live["active"] is True
        and live["lock_in_use"] is True
        and live["pin_unreadable"] is False
        and _quiet_since(live, settled_before)
        and _window_open(live, dt_util.utcnow())
        and _uses_left(live)
        and live["accesslimit_day_of_week_enabled"] is False
    )


def live_slot_settled(
    hass: HomeAssistant, keymaster_entry_id: str, slot: int, code: str
) -> bool:
    """Return whether the slot live holds nothing, or ``code`` at rest."""
    live = _live_slot(hass, keymaster_entry_id, slot)
    if live is None:
        return False
    if live["pin"] in (None, ""):
        return True
    return (
        bool(code)
        and live["pin"] == code
        and live["synced"] not in _BUSY
        and _quiet_since(live, dt_util.utcnow() - SETTLE_PERIOD)
    )


def _live_slot(
    hass: HomeAssistant, keymaster_entry_id: str, slot: int
) -> dict[str, Any] | None:
    """Return the slot's live fields, or ``None`` when any is missing."""
    missing = object()
    try:
        domain_data = hass.data.get("keymaster")
        coordinator = (
            domain_data.get("coordinator") if isinstance(domain_data, Mapping) else None
        )
        kmlocks = getattr(coordinator, "kmlocks", None)
        kmlock = (
            kmlocks.get(keymaster_entry_id) if isinstance(kmlocks, Mapping) else None
        )
        code_slots = getattr(kmlock, "code_slots", None)
        live = code_slots.get(slot) if isinstance(code_slots, Mapping) else None
        if live is None:
            return None
        values = {name: getattr(live, name, missing) for name in _FIELDS}
    except Exception:  # private Keymaster data must never break reads
        return None
    if any(value is missing for value in values.values()):
        return None
    return values


def _quiet_since(live: Mapping[str, Any], settled_before: datetime) -> bool:
    """Return whether no write or sync operation began after the cutoff."""
    return all(
        at is None or (_aware(at) and at <= settled_before)
        for at in (live["last_code_set_at"], live["sync_op_started_at"])
    )


def _window_open(live: Mapping[str, Any], now: datetime) -> bool:
    """Return whether the live access window admits the guest now."""
    if live["accesslimit_date_range_enabled"] is False:
        return True
    start = live["accesslimit_date_range_start"]
    end = live["accesslimit_date_range_end"]
    return (
        live["accesslimit_date_range_enabled"] is True
        and _aware(start)
        and _aware(end)
        and start <= now < end
    )


def _uses_left(live: Mapping[str, Any]) -> bool:
    """Return whether any live use limit still leaves the guest a use."""
    if live["accesslimit_count_enabled"] is False:
        return True
    count = live["accesslimit_count"]
    return (
        live["accesslimit_count_enabled"] is True
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count > 0
    )


def _aware(value: Any) -> bool:
    """Return whether a value is a timezone-aware datetime."""
    return isinstance(value, datetime) and value.tzinfo is not None
