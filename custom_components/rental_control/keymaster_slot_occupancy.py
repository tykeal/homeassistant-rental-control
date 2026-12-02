# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Decide whether an empty-looking Keymaster slot value may hide a code."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from typing import Final
from typing import Mapping

from homeassistant.core import HomeAssistant
from homeassistant.core import State

from .keymaster_masked_slots import slot_is_masked

if TYPE_CHECKING:
    from .keymaster_identity import CapabilityIdentity

# Values match ``CapabilityStatus`` members in ``keymaster_identity``.
HIDDEN_MASKED: Final = "masked"
HIDDEN_UNCONFIRMED: Final = "occupancy_unconfirmed"

_IN_USE: Final = "in_use"
_PIN_UNREADABLE: Final = "pin_unreadable"


def published_occupancy_status(attributes: Mapping[str, Any]) -> str | None:
    """Classify Keymaster 0.7+ occupancy attributes on an empty-looking PIN.

    Returns ``None`` when the slot is confirmed empty or when neither
    attribute exists (older Keymaster). ``in_use`` stays ``None`` until a
    lock sync, including right after a clear, so that and any partial or
    malformed combination stay unconfirmed. An occupied slot or an
    unreadable PIN is reported as masked.
    """
    has_in_use = _IN_USE in attributes
    has_unreadable = _PIN_UNREADABLE in attributes
    if not has_in_use and not has_unreadable:
        return None
    in_use = attributes.get(_IN_USE)
    unreadable = attributes.get(_PIN_UNREADABLE)
    if (
        not has_in_use
        or not has_unreadable
        or not (in_use is None or isinstance(in_use, bool))
        or not isinstance(unreadable, bool)
    ):
        return HIDDEN_UNCONFIRMED
    if unreadable or in_use is True:
        return HIDDEN_MASKED
    if in_use is None:
        return HIDDEN_UNCONFIRMED
    return None


def empty_slot_value_hidden_status(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    identity: CapabilityIdentity,
    state: State,
) -> str | None:
    """Return why an empty-looking slot value cannot be read as empty.

    Keymaster's private masked set is checked first so a stale published
    ``in_use: false`` never hides a newly masked slot. The published
    attributes are then checked independently, because Keymaster does not
    always record masked slots privately.
    """
    if slot_is_masked(hass, keymaster_entry_id, identity.slot):
        return HIDDEN_MASKED
    if identity.domain != "text" or not identity.property_key.endswith(".pin"):
        return None
    return published_occupancy_status(state.attributes)
