# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reload linked Rental Control entries after a Keymaster rename."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Set
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import slugify

from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.entry_info import entry_name
from ..const import COORDINATOR
from ..const import DOMAIN
from ..const import LOCK_MANAGER
from ..keymaster_runtime import lock_link_changed

_LOGGER = logging.getLogger(__name__)


def recheck_loaded_lock_name(
    hass: HomeAssistant,
    rc_entry: ConfigEntry,
    rc_entry_ids: Set[str],
    rename_reloads: MutableMapping[str, str],
) -> None:
    """Recheck a consumer's lock name once it finishes loading.

    A Keymaster rename while this entry was still setting up skipped
    it, so the name it loaded with may already be stale. A link changed
    since setup is left to the lock-link rebind.
    """
    association = AssociationTuple.from_config(rc_entry.data)
    if (
        association is None
        or association.mode is not AssociationMode.VERIFIED
        or association.verified_keymaster_entry_id is None
    ):
        return
    domain_data = hass.data.get(DOMAIN)
    runtime = (
        domain_data.get(rc_entry.entry_id) if isinstance(domain_data, dict) else None
    )
    coordinator = runtime.get(COORDINATOR) if isinstance(runtime, dict) else None
    if lock_link_changed(getattr(coordinator, "lock_link_at_setup", None), association):
        return
    keymaster_entry = hass.config_entries.async_get_entry(
        association.verified_keymaster_entry_id
    )
    if keymaster_entry is None or keymaster_entry.domain != LOCK_MANAGER:
        return
    reload_renamed_lock_consumers(
        hass,
        keymaster_entry,
        rc_entry_ids & {rc_entry.entry_id},
        rename_reloads,
    )


def reload_renamed_lock_consumers(
    hass: HomeAssistant,
    keymaster_entry: ConfigEntry,
    rc_entry_ids: Set[str],
    rename_reloads: MutableMapping[str, str],
) -> None:
    """Reload loaded RC entries whose linked Keymaster lock was renamed.

    Each RC entry is reloaded at most once per new lock name so a
    reload that does not settle the name cannot loop.
    """
    data = getattr(keymaster_entry, "data", None)
    raw_name = data.get("lockname") if isinstance(data, Mapping) else None
    if not isinstance(raw_name, str) or not raw_name.strip():
        return
    new_name = slugify(raw_name.strip())
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return
    for rc_entry_id in sorted(rc_entry_ids):
        rc_entry = hass.config_entries.async_get_entry(rc_entry_id)
        runtime = domain_data.get(rc_entry_id)
        if (
            rc_entry is None
            or rc_entry.state is not ConfigEntryState.LOADED
            or not isinstance(runtime, dict)
        ):
            continue
        association = AssociationTuple.from_config(rc_entry.data)
        if (
            association is None
            or association.mode is not AssociationMode.VERIFIED
            or association.verified_keymaster_entry_id != keymaster_entry.entry_id
        ):
            continue
        coordinator = runtime.get(COORDINATOR)
        if coordinator is None or not hasattr(coordinator, "lockname"):
            continue
        if coordinator.lockname == new_name:
            rename_reloads.pop(rc_entry_id, None)
            continue
        if rename_reloads.get(rc_entry_id) == new_name:
            continue
        rename_reloads[rc_entry_id] = new_name
        _LOGGER.info(
            "Reloading %s for the renamed Keymaster lock",
            entry_name(hass, rc_entry_id),
        )
        hass.config_entries.async_schedule_reload(rc_entry_id)
