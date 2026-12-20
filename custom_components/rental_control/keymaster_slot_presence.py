# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Confirm that Keymaster reports a slot's PIN live on the physical lock.

The slot's PIN text holds the configured code, which Keymaster stores
before the lock accepts it. Its ``synced`` sensor reports whether the lock
holds that code, and its ``active`` sensor whether the slot opens the lock
now, use limits and access windows included. ``Synced`` may be set before
the lock confirms a write, and a masked lock read falls back to the
configured PIN, so the PIN text must also report the lock's last read
showing the slot in use with a readable code, and Keymaster must not flag
the slot masked. For a while after a write Keymaster keeps the configured
PIN and ``Synced`` even when the lock returns another code, so the PIN
text and sync state must also have settled well past that grace period.
A lock Keymaster never reads PINs from, because its entry skips PIN
reads or its Zigbee provider substitutes the code it last wrote, cannot
confirm the PIN at all. While any Rental Control operation holds or awaits
the slot, its reported state may be about to change, so it confirms
nothing. Keymaster marks a slot it starts to reset or write in its own
lock data before it notifies its entities, so that live data must also
show the slot synced, active, holding the same PIN read in use and
readable, and settled since its last write. Only all of these together show that a guest can
use the slot's PIN; anything unresolved counts as unconfirmed.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from typing import Any
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .keymaster_identity import CapabilityIdentity
from .keymaster_identity import CapabilityRegistryIndex
from .keymaster_identity import resolve_capability_identity
from .keymaster_masked_slots import slot_is_masked
from .keymaster_slot_operations import slot_operation_claimed

_LIVE_STATES: Final = (
    ("binary_sensor", "active", "on"),
    ("sensor", "synced", "Synced"),
    ("text", "pin", None),
)
# Keymaster's post-write grace is 60 seconds; wait well past it.
_SETTLED: Final = timedelta(minutes=5)
# Providers that report a cached PIN when the lock returns none.
_CACHED_PIN_PLATFORMS: Final = frozenset({"mqtt", "zha"})


def lock_confirms_slot(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    generation: int,
    slot: int,
    code: str,
    registry_index: CapabilityRegistryIndex | None = None,
) -> bool:
    """Return whether Keymaster reports ``code`` read live on the lock."""
    settled_before = dt_util.utcnow() - _SETTLED
    if (
        not _reads_lock_pins(hass, keymaster_entry_id)
        or slot_is_masked(hass, keymaster_entry_id, slot)
        or slot_operation_claimed(hass, keymaster_entry_id, slot)
        or not _keymaster_reports_live(
            hass, keymaster_entry_id, slot, code, settled_before
        )
    ):
        return False
    index = registry_index or CapabilityRegistryIndex.build(hass)
    for domain, name, expected in _LIVE_STATES:
        key = f"{domain}.code_slots:{slot}.{name}"
        identity = CapabilityIdentity(
            keymaster_entry_id=keymaster_entry_id,
            platform="keymaster",
            domain=domain,
            property_key=key,
            slot=slot,
            unique_id=f"{keymaster_entry_id}_{slugify(key)}",
            generation=generation,
        )
        resolution = resolve_capability_identity(hass, identity, registry_index=index)
        state = (
            hass.states.get(resolution.entity_id)
            if resolution.ready and resolution.entity_id is not None
            else None
        )
        if state is None or not _confirms(state, expected):
            return False
        if domain != "binary_sensor" and not _settled(state, settled_before):
            return False
    return True


def _reads_lock_pins(hass: HomeAssistant, keymaster_entry_id: str) -> bool:
    """Return whether Keymaster reads this lock's PINs back from the lock."""
    entry = hass.config_entries.async_get_entry(keymaster_entry_id)
    if entry is None or entry.data.get("skip_pin_reads", False) is not False:
        return False
    lock_entity_id = entry.data.get("lock_entity_id")
    lock = (
        er.async_get(hass).async_get(lock_entity_id)
        if isinstance(lock_entity_id, str)
        else None
    )
    return lock is not None and lock.platform not in _CACHED_PIN_PLATFORMS


def _keymaster_reports_live(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    slot: int,
    code: str,
    settled_before: datetime,
) -> bool:
    """Return whether Keymaster's live lock data shows ``code`` in use.

    The slot must be synced and active, hold ``code``, and the lock's last
    read must show it in use and readable, with no write or sync operation
    since ``settled_before``. This reads Keymaster's private lock data
    defensively; any shape it does not recognise counts as unconfirmed.
    """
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
        values = {
            name: getattr(live, name, None)
            for name in (
                "synced",
                "pin",
                "active",
                "lock_in_use",
                "pin_unreadable",
                "last_code_set_at",
                "sync_op_started_at",
            )
        }
    except Exception:  # private Keymaster data must never break reads
        return False
    return (
        live is not None
        and isinstance(values["synced"], str)
        and values["synced"] == "Synced"
        and values["pin"] == code
        and values["active"] is True
        and values["lock_in_use"] is True
        and values["pin_unreadable"] is False
        and all(
            at is None
            or (
                isinstance(at, datetime)
                and at.tzinfo is not None
                and at <= settled_before
            )
            for at in (values["last_code_set_at"], values["sync_op_started_at"])
        )
    )


def _settled(state: Any, settled_before: datetime) -> bool:
    """Return whether a state and its attributes last changed long enough ago."""
    updated = getattr(state, "last_updated", None)
    return isinstance(updated, datetime) and updated <= settled_before


def _confirms(state: Any, expected: str | None) -> bool:
    """Return whether one state confirms the slot; PINs by their lock read."""
    if expected is not None:
        return bool(state.state == expected)
    return (
        state.attributes.get("in_use") is True
        and state.attributes.get("pin_unreadable") is False
    )
