# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Withhold new codes on a lock until every entry on it has read it.

The adoption gate waits for the entries enrolled in it, but an entry
whose setup fails or is deferred for a retry is unregistered from it
before it ever reads its slots. Until it does, the codes already
programmed in those slots are recorded nowhere, so another entry on the
same physical lock could be issued one of them. This holds new codes
for every entry sharing a lock with such a sibling.

A disabled sibling never holds the lock. It runs no cycle, so a hold
for it could only end by enabling or deleting it, and the codes it
issued are still recorded: while the registry is intact they reserve
its codes, and once the registry is lost the adoption gate already
waits for disabled entries (#854).

A hold that outlasts the adoption gate's grace period is logged and
notified once per blocking entry, and the notice is withdrawn once the
hold ends.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
import logging
from time import monotonic
from typing import TYPE_CHECKING
from typing import Any

from homeassistant.components.persistent_notification import async_create
from homeassistant.components.persistent_notification import async_dismiss

from ..const import DOMAIN
from ..const import NAME
from . import entry_info
from .allocator_protocol import AllocatorState
from .models import ObservedLock
from .recovery import ADOPTION_GATE_WARNING_SECONDS
from .recovery import is_observed
from .registry_mutation import after_commit

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)
_NOTIFICATION_PREFIX = f"{DOMAIN}_lock_hold"

__all__ = [
    "forget_entry",
    "lock_aliases",
    "lock_hold_notification_id",
    "record_observed_lock",
    "report_lock_holds",
    "unobserved_lock_siblings",
]


def lock_hold_notification_id(entry_id: str) -> str:
    """Return the notification id for the hold one entry places."""
    return f"{_NOTIFICATION_PREFIX}_{entry_id}"


def lock_aliases(hass: Any, data: object) -> frozenset[str]:
    """Return every key the physical lock of an entry is known by.

    A linked entry tracks its lock by Keymaster entry ID and an unlinked
    upgraded entry by the slug of its stored lock name, so two entries
    on one lock can track it under different keys until both are
    linked. A linked entry is therefore also known by the slug of its
    Keymaster lock name. A lockless entry has no lock.
    """
    from ..helpers import configured_lock_slug
    from ..keymaster_runtime import derived_lock_name
    from ..keymaster_runtime import lock_tracking_key

    if not isinstance(data, Mapping):
        return frozenset()
    key = lock_tracking_key(data)
    if key is None:
        return frozenset()
    slug = configured_lock_slug(derived_lock_name(hass, data))
    return frozenset(alias for alias in (key, slug) if alias)


def record_observed_lock(
    allocator: DoorCodeAllocator, entry_id: str, observed: ObservedLock
) -> None:
    """Remember that an entry has read its lock in full in this process.

    Unlike an adoption, this survives later incomplete cycles and
    reloads: the codes the lock held when it was read are recorded, so
    the entry no longer holds its siblings unless its lock or slot range
    changes to one it has not read.
    """
    allocator._observed_locks[entry_id] = observed


def _configured_entries(allocator: DoorCodeAllocator) -> list[Any]:
    """Return this integration's config entries, if they can be listed."""
    entries = getattr(allocator.hass, "config_entries", None)
    lister = getattr(entries, "async_entries", None)
    return list(lister(DOMAIN)) if callable(lister) else []


def _blocks(allocator: DoorCodeAllocator, entry: Any) -> bool:
    """Return whether an entry has codes in its lock that nobody has read."""
    observed: Mapping[str, ObservedLock] = getattr(allocator, "_observed_locks", {})
    return (
        entry.entry_id not in allocator._pending_adoption
        and getattr(entry, "disabled_by", None) is None
        and not is_observed(observed.get(entry.entry_id), getattr(entry, "data", None))
    )


def unobserved_lock_siblings(
    allocator: DoorCodeAllocator, entry_id: str
) -> frozenset[str]:
    """Return enabled entries on this entry's lock that have not read it.

    An entry still in the adoption gate is left to the gate, which
    already knows whether its lock has been read.
    """
    own = entry_info.config_entry(allocator.hass, entry_id)
    aliases = lock_aliases(allocator.hass, getattr(own, "data", None))
    if not aliases:
        return frozenset()
    return frozenset(
        entry.entry_id
        for entry in _configured_entries(allocator)
        if entry.entry_id != entry_id
        and _blocks(allocator, entry)
        and lock_aliases(allocator.hass, getattr(entry, "data", None)) & aliases
    )


def _current_holds(allocator: DoorCodeAllocator) -> dict[str, frozenset[str]]:
    """Return each blocking entry mapped to the enabled siblings it holds.

    Once every entry has read its lock, no lock is resolved at all.
    """
    entries = _configured_entries(allocator)
    blockers = [entry for entry in entries if _blocks(allocator, entry)]
    if not blockers:
        return {}
    by_alias: dict[str, set[str]] = {}
    for entry in entries:
        if getattr(entry, "disabled_by", None) is not None:
            continue
        for alias in lock_aliases(allocator.hass, getattr(entry, "data", None)):
            by_alias.setdefault(alias, set()).add(entry.entry_id)
    holds: dict[str, frozenset[str]] = {}
    for entry in blockers:
        aliases = lock_aliases(allocator.hass, getattr(entry, "data", None))
        held = frozenset().union(*(by_alias[alias] for alias in aliases))
        held -= {entry.entry_id}
        if held:
            holds[entry.entry_id] = held
    return holds


def forget_entry(allocator: AllocatorState, entry_id: str) -> None:
    """Drop a removed entry's lock reading and withdraw any hold it placed."""
    allocator._observed_locks.pop(entry_id, None)
    _end_hold(allocator, entry_id)


def _end_hold(allocator: AllocatorState, entry_id: str) -> None:
    """Forget one entry's hold, withdrawing its notice if it was reported."""
    tracked = allocator._lock_holds.pop(entry_id, None)
    if tracked is None or not tracked[1]:
        return
    _LOGGER.info("Entry %s no longer withholds new door codes on its lock", entry_id)
    after_commit(
        allocator,
        partial(async_dismiss, allocator.hass, lock_hold_notification_id(entry_id)),
    )


def report_lock_holds(allocator: DoorCodeAllocator) -> None:
    """Log and notify, once, a lock hold that outlasts the grace period.

    A sibling whose setup is retried normally reads its lock within the
    grace period, so only a hold that persists is reported. Each ended
    hold is forgotten, and a reported one has its notice withdrawn.
    """
    tracked: dict[str, tuple[float, bool]] = allocator._lock_holds
    holds = _current_holds(allocator)
    now = monotonic()
    for entry_id in set(tracked) - set(holds):
        _end_hold(allocator, entry_id)
    for entry_id, held in holds.items():
        since, reported = tracked.setdefault(entry_id, (now, False))
        if reported or now - since < ADOPTION_GATE_WARNING_SECONDS:
            continue
        tracked[entry_id] = (since, True)
        _report_hold(allocator, entry_id, held)


def _report_hold(
    allocator: DoorCodeAllocator, entry_id: str, held: frozenset[str]
) -> None:
    """Log and notify that one entry withholds codes from its siblings."""
    from ..keymaster_runtime import lock_tracking_key

    hass = allocator.hass
    entry = entry_info.config_entry(hass, entry_id)
    data = getattr(entry, "data", None)
    lock_key = lock_tracking_key(data) if isinstance(data, Mapping) else None
    lock = entry_info.lock_label(hass, lock_key or "")
    name = entry_info.entry_name(hass, entry_id)
    state = getattr(getattr(entry, "state", None), "value", None)
    _LOGGER.warning(
        "Entry %s (%s) has not read the door codes already in lock %s "
        "(setup state: %s), so new codes are withheld from the %d other "
        "entries on that lock (%s). Codes resume once it reads its slots: "
        "fix and reload it, disable it, or delete it after clearing its "
        "codes from the lock.",
        name,
        entry_id,
        lock,
        state or "unknown",
        len(held),
        ", ".join(sorted(held)),
    )
    others = ", ".join(sorted(entry_info.entry_name(hass, other) for other in held))
    message = (
        f"Rental Control is not issuing new door codes for {others}, "
        f"because they share {lock} with {name}, which has not read the "
        "door codes already programmed in that lock. A new code could "
        "otherwise match one of them. Codes resume once it reads its "
        f"slots: fix and reload {name}, disable it, or clear its codes "
        "from the lock and delete it."
    )
    after_commit(
        allocator,
        partial(
            async_create,
            hass,
            message,
            title=f"{NAME} door codes withheld",
            notification_id=lock_hold_notification_id(entry_id),
        ),
    )
