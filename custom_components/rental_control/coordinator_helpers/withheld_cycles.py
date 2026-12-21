# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Operator reporting for allocator cycles withheld from an entry.

Each change of a withheld cycle's reason or detail is logged once at
WARNING and kept on the allocator for diagnostics. When adoption stays
pending although every managed slot was read on consecutive refreshes,
a Repair names the reason, never a guest or a code, and is deleted as
soon as a cycle commits. Diagnostics read the same per-entry record.
"""

from __future__ import annotations

import logging
from typing import Any
from typing import Final

from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_delete_issue

from ..allocator.entry_info import entry_name
from ..const import DOMAIN

ADOPTION_WITHHELD_PREFIX: Final = "adoption_withheld_"
WITHHELD_REFRESHES: Final = 2
_LOGGER = logging.getLogger(__name__)


def issue_id(entry_id: str) -> str:
    """Return the Repair ID of one entry's withheld adoption."""
    return f"{ADOPTION_WITHHELD_PREFIX}{entry_id}"


def _reports(allocator: Any) -> dict[str, tuple[str, str | None, int]]:
    """Return per entry: (reason, detail, consecutive fully read refreshes)."""
    reported = getattr(allocator, "_blocked_cycle_reports", None)
    if not isinstance(reported, dict):
        reported = {}
        allocator._blocked_cycle_reports = reported
    return reported


def report(
    hass: Any,
    allocator: Any,
    entry_id: str,
    result: Any,
    unread_slots: frozenset[int] | set[int],
) -> None:
    """Log, record and raise or clear the Repair for an entry's cycle."""
    reported = _reports(allocator)
    reason = getattr(result, "blocked_reason", None)
    if reason is None:
        if reported.pop(entry_id, None) is not None:
            _delete_issue(hass, entry_id)
        return
    detail = getattr(result, "blocked_detail", None)
    previous = reported.get(entry_id)
    if previous is not None and previous[:2] == (reason, detail):
        _LOGGER.debug(
            "Shared code allocator still withholds the cycle for entry %s: %s (%s)",
            entry_id,
            reason,
            detail,
        )
    else:
        _LOGGER.warning(
            "Shared code allocator withheld the cycle for entry %s: %s (%s)",
            entry_id,
            reason,
            detail or "no further detail",
        )
    pending = entry_id in getattr(allocator, "_pending_adoption", ())
    count = (previous[2] if previous else 0) + 1 if pending and not unread_slots else 0
    reported[entry_id] = (reason, detail, count)
    if count >= WITHHELD_REFRESHES:
        _raise_issue(hass, entry_id, f"{reason}: {detail}" if detail else reason)
    elif previous is not None and previous[2] >= WITHHELD_REFRESHES:
        _delete_issue(hass, entry_id)


def forget_entry(hass: Any, allocator: Any, entry_id: str) -> None:
    """Forget an unloaded or removed entry's withhold and delete its Repair."""
    if allocator is not None:
        _reports(allocator).pop(entry_id, None)
    _delete_issue(hass, entry_id)


def _raise_issue(hass: Any, entry_id: str, reason: str) -> None:
    """Create or update the entry's withheld adoption Repair."""
    try:
        async_create_issue(
            hass,
            DOMAIN,
            issue_id(entry_id),
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            translation_key="adoption_withheld",
            translation_placeholders={
                "entry_name": entry_name(hass, entry_id),
                "reason": reason,
            },
        )
    except Exception:
        _LOGGER.warning("Failed to raise the Rental Control adoption Repair")


def _delete_issue(hass: Any, entry_id: str) -> None:
    """Delete the entry's withheld adoption Repair."""
    try:
        async_delete_issue(hass, DOMAIN, issue_id(entry_id))
    except Exception:
        _LOGGER.debug("Failed to delete the Rental Control adoption Repair")
