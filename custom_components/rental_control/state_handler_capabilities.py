# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Fresh capability revalidation for Keymaster state feedback."""

from __future__ import annotations

from typing import Collection
from typing import Mapping

from homeassistant.core import HomeAssistant

from .keymaster_identity import CapabilityRegistryIndex
from .keymaster_identity import CapabilityResolution
from .keymaster_identity import resolve_capability_identity
from .keymaster_identity import slot_value_observable


def fresh_slot_capabilities(
    hass: HomeAssistant,
    current: Mapping[str, CapabilityResolution],
    slot_num: int,
    keys: Collection[str] | None = None,
) -> dict[str, str]:
    """Return slot capabilities whose cached and fresh resolutions agree.

    Keymaster can mask a slot without changing its already-``unknown``
    entity states, so cached lifecycle resolutions are re-resolved here.
    """
    registry_index = CapabilityRegistryIndex.build(hass)
    fresh_ids: dict[str, str] = {}
    for key, resolution in current.items():
        identity = resolution.identity
        entity_id = resolution.entity_id
        if (
            (keys is not None and key not in keys)
            or identity is None
            or entity_id is None
            or identity.slot != slot_num
            or not slot_value_observable(resolution)
        ):
            continue
        fresh = resolve_capability_identity(
            hass, identity, registry_index=registry_index
        )
        if (
            slot_value_observable(fresh)
            and fresh.entity_id == entity_id
            and fresh.identity == identity
        ):
            fresh_ids[key] = entity_id
    return fresh_ids
