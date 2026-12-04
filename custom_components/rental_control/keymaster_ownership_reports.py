# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Deduplicated reporting for Keymaster slot-ownership safety stops."""

from __future__ import annotations

import logging
from typing import Any

_REPORTS_ATTR = "_slot_ownership_reports"


def _reported(coordinator: Any) -> set[tuple[int, str]]:
    """Return the per-entry set of active ownership-mismatch reports."""
    reported = getattr(coordinator, _REPORTS_ATTR, None)
    if not isinstance(reported, set):
        reported = set()
        setattr(coordinator, _REPORTS_ATTR, reported)
    return reported


def _entry_label(coordinator: Any) -> str:
    """Return a non-sensitive label naming the Rental Control entry."""
    config_entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(config_entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    title = getattr(config_entry, "title", None)
    if isinstance(title, str) and title:
        return f"{title} ({entry_id})"
    return str(entry_id)


def report_slot_ownership_mismatch(
    coordinator: Any, slot: int, operation: str, logger: logging.Logger
) -> None:
    """Log one actionable WARNING per slot and operation; repeats are DEBUG."""
    reported = _reported(coordinator)
    key = (slot, operation)
    lockname = getattr(coordinator, "lockname", None)
    if key in reported:
        logger.debug(
            "Slot %d on lock %s still fails ownership verification; skipping %s again",
            slot,
            lockname,
            operation,
        )
        return
    reported.add(key)
    logger.warning(
        "Rental Control entry %s skipped %s on lock %s slot %d: slot ownership "
        "check failed because the slot no longer matches the booking Rental "
        "Control assigned to it; nothing was written. If the slot was edited by hand or is used by "
        "another booking, correct or clear it in Keymaster; Rental Control "
        "retries on later refreshes and logs this again only if it recurs "
        "after succeeding",
        _entry_label(coordinator),
        operation,
        lockname,
        slot,
    )


def clear_slot_ownership_mismatch(coordinator: Any, slot: int, operation: str) -> None:
    """Forget a resolved ownership mismatch so a recurrence warns again."""
    reported = getattr(coordinator, _REPORTS_ATTR, None)
    if isinstance(reported, set):
        reported.discard((slot, operation))
