# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Confirm that Keymaster reports a slot's PIN live on the physical lock.

The slot's PIN text holds the configured code, which Keymaster stores
before the lock accepts it. Its ``synced`` sensor reports whether the lock
holds that code, and its ``active`` sensor whether the slot opens the lock
now, use limits and access windows included. ``Synced`` may be set before
the lock confirms a write, and a masked lock read falls back to the
configured PIN, so the PIN text must also report the lock's last read
showing the slot in use with a readable code. Only all of these together
show that a guest can use the slot's PIN; anything unresolved counts as
unconfirmed.
"""

from __future__ import annotations

from typing import Any
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.util import slugify

from .keymaster_identity import CapabilityIdentity
from .keymaster_identity import CapabilityRegistryIndex
from .keymaster_identity import resolve_capability_identity

_LIVE_STATES: Final = (
    ("binary_sensor", "active", "on"),
    ("sensor", "synced", "Synced"),
    ("text", "pin", None),
)


def lock_confirms_slot(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    generation: int,
    slot: int,
    registry_index: CapabilityRegistryIndex | None = None,
) -> bool:
    """Return whether Keymaster reports the slot's PIN read live on the lock."""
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
    return True


def _confirms(state: Any, expected: str | None) -> bool:
    """Return whether one state confirms the slot; PINs by their lock read."""
    if expected is not None:
        return bool(state.state == expected)
    return (
        state.attributes.get("in_use") is True
        and state.attributes.get("pin_unreadable") is False
    )
