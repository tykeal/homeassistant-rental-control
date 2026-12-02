# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Defensive probe of Keymaster's private masked code slot data."""

from __future__ import annotations

import logging
from typing import Final
from typing import Mapping

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_KEYMASTER_DOMAIN: Final = "keymaster"
_KEYMASTER_COORDINATOR_KEY: Final = "coordinator"

_masked_probe_fallback_logged = False


def _log_masked_probe_fallback(reason: str) -> None:
    """Log once that Keymaster's masked-slot data is not usable."""
    global _masked_probe_fallback_logged
    if _masked_probe_fallback_logged:
        return
    _masked_probe_fallback_logged = True
    _LOGGER.debug(
        "Keymaster masked code slot data unavailable (%s); "
        "treating unknown slot values as empty",
        reason,
    )


def keymaster_masked_slots(
    hass: HomeAssistant, keymaster_entry_id: str
) -> frozenset[int] | None:
    """Return slots Keymaster flags as occupied with an unreadable PIN.

    Keymaster publishes ``unknown`` both for an empty slot and for an
    occupied slot whose PIN a write-only lock cannot return, and only its
    private ``KeymasterLock.masked_code_slots`` tells them apart. Until a
    public signal exists (https://github.com/FutureTense/keymaster/issues/871)
    this reads that private set defensively and returns ``None`` when its
    shape is not recognised, so callers keep treating ``unknown`` as empty.
    """
    try:
        domain_data = hass.data.get(_KEYMASTER_DOMAIN)
        if not isinstance(domain_data, Mapping):
            _log_masked_probe_fallback("no Keymaster data")
            return None
        kmlocks = getattr(domain_data.get(_KEYMASTER_COORDINATOR_KEY), "kmlocks", None)
        if not isinstance(kmlocks, Mapping):
            _log_masked_probe_fallback("no Keymaster lock mapping")
            return None
        kmlock = kmlocks.get(keymaster_entry_id)
        if kmlock is None:
            return None
        masked = getattr(kmlock, "masked_code_slots", None)
    except Exception:  # private Keymaster API must never break reads
        _log_masked_probe_fallback("Keymaster data raised")
        return None
    if not isinstance(masked, (set, frozenset)) or not all(
        isinstance(slot, int) and not isinstance(slot, bool) for slot in masked
    ):
        _log_masked_probe_fallback("unexpected masked slot shape")
        return None
    return frozenset(masked)


def slot_is_masked(hass: HomeAssistant, keymaster_entry_id: str, slot: int) -> bool:
    """Return whether Keymaster flags this slot as holding an unreadable PIN."""
    return slot in (keymaster_masked_slots(hass, keymaster_entry_id) or ())
