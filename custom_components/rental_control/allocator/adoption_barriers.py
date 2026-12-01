# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Persisted adoption barriers for locks whose codes the registry dropped.

A lock-link commit can leave an entry on a lock whose programmed codes the
registry does not record: a heal releases the records of the lock it stays
on, and a switch, added lock or link points the entry at a lock it has not
read yet. Until a complete cycle reads that lock, no entry may be issued a code
that might already sit in it. The commit therefore records a barrier in the
protected snapshot together with the change. Startup restores it, even for
a disabled entry, so neither an unload nor a restart opens the gate. Only a
sound adoption of the barrier's lock, the entry's removal, or a later
lock-link change of the entry replaces it.
"""

from __future__ import annotations

from collections.abc import Mapping
from time import monotonic
from typing import Any

from .recovery import ADOPTION_GATE_WARNING_SECONDS

ADOPTION_BARRIERS = "adoption_barriers"


def valid_adoption_barrier_section(payload: object) -> bool:
    """Validate a sorted list of unique per-entry target lock barriers."""
    if not isinstance(payload, list):
        return False
    entries: list[str] = []
    for item in payload:
        if (
            not isinstance(item, dict)
            or set(item) != {"rc_entry_id", "lock_key"}
            or not isinstance(item["rc_entry_id"], str)
            or not item["rc_entry_id"]
            or not isinstance(item["lock_key"], str)
            or not item["lock_key"]
        ):
            return False
        entries.append(item["rc_entry_id"])
    return entries == sorted(set(entries))


def serialize_adoption_barriers(barriers: Mapping[str, str]) -> list[dict[str, str]]:
    """Return the persisted form of the barriers, sorted by entry."""
    return [
        {"rc_entry_id": entry_id, "lock_key": barriers[entry_id]}
        for entry_id in sorted(barriers)
    ]


def adoption_barriers_from_data(data: Mapping[str, Any]) -> dict[str, str]:
    """Return a validated snapshot's barriers; older snapshots have none."""
    return {
        item["rc_entry_id"]: item["lock_key"]
        for item in data.get(ADOPTION_BARRIERS, [])
    }


def set_entry_barrier(
    data: dict[str, Any], rc_entry_id: str, lock_key: str | None
) -> None:
    """Replace one entry's barrier in staged snapshot data."""
    barriers = adoption_barriers_from_data(data)
    barriers.pop(rc_entry_id, None)
    if lock_key is not None:
        barriers[rc_entry_id] = lock_key
    data[ADOPTION_BARRIERS] = serialize_adoption_barriers(barriers)


def hold_for_adoption(allocator: Any, rc_entry_id: str, lock_key: str) -> None:
    """Keep an entry pending adoption until its lock ``lock_key`` is read."""
    allocator._readoption_barriers[rc_entry_id] = lock_key
    allocator._pending_adoption.add(rc_entry_id)
    if allocator._gate_deadline == 0.0:
        allocator._gate_deadline = monotonic() + ADOPTION_GATE_WARNING_SECONDS
        allocator._gate_warning_sent = False


def restore_adoption_barriers(allocator: Any, data: Mapping[str, Any]) -> None:
    """Restore persisted barriers of configured entries, enabled or not.

    A barrier of an entry that no longer exists guards nothing; the next
    staged commit drops it from the snapshot.
    """
    get_entry = allocator.hass.config_entries.async_get_entry
    for rc_entry_id, lock_key in adoption_barriers_from_data(data).items():
        if get_entry(rc_entry_id) is not None:
            hold_for_adoption(allocator, rc_entry_id, lock_key)


def barrier_allows_adoption(
    allocator: Any, rc_entry_id: str, lockname: str | None
) -> bool:
    """Return whether a sound read of ``lockname`` lifts the entry's barrier."""
    lock_key = allocator._readoption_barriers.get(rc_entry_id)
    return lock_key is None or lock_key == lockname


__all__ = [
    "ADOPTION_BARRIERS",
    "adoption_barriers_from_data",
    "barrier_allows_adoption",
    "hold_for_adoption",
    "restore_adoption_barriers",
    "serialize_adoption_barriers",
    "set_entry_barrier",
    "valid_adoption_barrier_section",
]
