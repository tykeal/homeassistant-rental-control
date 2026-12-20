# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Confirm that Keymaster reports a slot's PIN live on the physical lock.

The slot's PIN text holds the configured code, which Keymaster stores
before the lock accepts it. Its ``synced`` sensor reports whether the lock
holds that code, and its ``active`` sensor whether the slot opens the lock
now, use limits and access windows included. Only both together show that
a guest can use the slot's PIN; anything unresolved counts as unconfirmed.
"""

from __future__ import annotations

from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.util import slugify

from .keymaster_identity import CapabilityIdentity
from .keymaster_identity import CapabilityRegistryIndex
from .keymaster_identity import resolve_capability_identity

_LIVE_STATES: Final = (
    ("binary_sensor", "active", "on"),
    ("sensor", "synced", "Synced"),
)


def lock_confirms_slot(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    generation: int,
    slot: int,
    registry_index: CapabilityRegistryIndex | None = None,
) -> bool:
    """Return whether Keymaster reports the slot synced to and active on the lock."""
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
        if state is None or state.state != expected:
            return False
    return True
