# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Repairs that show which adoption barrier pauses new door codes.

An adoption barrier withholds new codes from every entry, because all
entries share one code space, until its lock is read. The entry holding it
may be disabled or unloaded and so have no coordinator to report it, so the
Repairs follow the allocator's barriers directly: one per barrier, named by
its entry and lock, raised and cleared wherever the barriers change. The
Repairs carry no config entry, because Home Assistant hides the Repairs of a
disabled entry, so removing an entry closes its Repairs explicitly.
"""

from __future__ import annotations

import logging
from typing import Any
from typing import Final

from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry

from ..const import DOMAIN
from .entry_info import entry_name
from .entry_info import lock_label

ADOPTION_BARRIER_ISSUE_PREFIX: Final = "adoption_barrier_"
_LOGGER = logging.getLogger(__name__)


def barrier_issue_id(rc_entry_id: str, lock_key: str) -> str:
    """Return the Repair ID of one entry's barrier on one lock.

    The lock is part of the ID so a Fix that moves the barrier to another
    lock leaves a new Repair rather than closing the one it replaces.
    """
    return f"{ADOPTION_BARRIER_ISSUE_PREFIX}{rc_entry_id}_{lock_key}"


def sync_barrier_repairs(allocator: Any) -> None:
    """Raise a Repair for each live barrier and clear the rest."""
    hass = allocator.hass
    if not isinstance(getattr(hass, "data", None), dict):
        return
    try:
        _sync(hass, dict(allocator._readoption_barriers))
    except Exception:
        _LOGGER.warning("Failed to update Rental Control door code Repairs")


def dismiss_barrier_repairs(hass: Any, rc_entry_id: str) -> None:
    """Close the Repairs of a removed entry."""
    if not isinstance(getattr(hass, "data", None), dict):
        return
    try:
        for (issue_domain, issue_id), issue in tuple(
            async_get_issue_registry(hass).issues.items()
        ):
            if (
                issue_domain == DOMAIN
                and issue_id.startswith(ADOPTION_BARRIER_ISSUE_PREFIX)
                and issue.data
                and issue.data.get("entry_id") == rc_entry_id
            ):
                async_delete_issue(hass, DOMAIN, issue_id)
    except Exception:
        _LOGGER.warning("Failed to clear Rental Control door code Repairs")


def _sync(hass: Any, barriers: dict[str, str]) -> None:
    """Reconcile the issue registry with ``barriers``."""
    get_entry = hass.config_entries.async_get_entry
    current = {
        barrier_issue_id(rc_entry_id, lock_key): (rc_entry_id, lock_key)
        for rc_entry_id, lock_key in barriers.items()
        if get_entry(rc_entry_id) is not None
    }
    for issue_domain, issue_id in tuple(async_get_issue_registry(hass).issues):
        if (
            issue_domain == DOMAIN
            and issue_id.startswith(ADOPTION_BARRIER_ISSUE_PREFIX)
            and issue_id not in current
        ):
            async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, (rc_entry_id, lock_key) in current.items():
        async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            data={"entry_id": rc_entry_id, "lock_key": lock_key},
            is_fixable=True,
            is_persistent=False,
            issue_domain=DOMAIN,
            severity=IssueSeverity.WARNING,
            translation_key="adoption_barrier",
            translation_placeholders={
                "entry_name": entry_name(hass, rc_entry_id),
                "lock_name": lock_label(hass, lock_key),
            },
        )


__all__ = [
    "ADOPTION_BARRIER_ISSUE_PREFIX",
    "barrier_issue_id",
    "dismiss_barrier_repairs",
    "sync_barrier_repairs",
]
