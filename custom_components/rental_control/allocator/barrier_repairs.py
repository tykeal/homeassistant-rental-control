# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Repairs that show which adoption barrier pauses new door codes.

An adoption barrier withholds new codes from every entry, because all
entries share one code space, until its lock is read. The entry holding it
may be disabled or unloaded and so have no coordinator to report it, so the
Repairs follow the allocator's barriers directly: one per barrier, named by
its entry and lock, raised and cleared wherever the barriers change.

A healthy switch or reload holds a barrier only until its first read, so
the Repair of an enabled entry waits out a short grace period and is raised
only if the same barrier is still there. A disabled entry never reads its
lock, so its Repair is raised at once. The Repairs carry no config entry,
because Home Assistant hides the Repairs of a disabled entry.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
import logging
from typing import Any
from typing import Final

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE
from homeassistant.core import Event
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry

from ..const import DOMAIN
from .entry_info import entry_name
from .entry_info import lock_label

ADOPTION_BARRIER_ISSUE_PREFIX: Final = "adoption_barrier_"
BARRIER_REPAIR_GRACE_SECONDS: Final = 60
_TIMERS_KEY: Final = f"{DOMAIN}_barrier_repair_timers"
_LOGGER = logging.getLogger(__name__)


@dataclass
class _GraceTimers:
    """Pending delayed Repairs of one Home Assistant instance."""

    pending: dict[str, CALLBACK_TYPE] = field(default_factory=dict)
    stop_unsub: CALLBACK_TYPE | None = None
    stopping: bool = False


def barrier_issue_id(rc_entry_id: str, lock_key: str) -> str:
    """Return the Repair ID of one entry's barrier on one lock.

    The lock is part of the ID so a Fix that moves the barrier to another
    lock leaves a new Repair rather than closing the one it replaces.
    """
    return f"{ADOPTION_BARRIER_ISSUE_PREFIX}{rc_entry_id}_{lock_key}"


def sync_barrier_repairs(allocator: Any) -> None:
    """Raise a Repair for each live barrier and clear the rest."""
    hass: Any = getattr(allocator, "hass", None)
    if not isinstance(getattr(hass, "data", None), dict):
        return
    try:
        _sync(hass, dict(allocator._readoption_barriers))
    except Exception:
        _LOGGER.warning("Failed to update Rental Control door code Repairs")


def dismiss_barrier_repairs(hass: HomeAssistant, rc_entry_id: str) -> None:
    """Close the Repairs and grace timers of a removed entry."""
    if not isinstance(getattr(hass, "data", None), dict):
        return
    try:
        prefix = barrier_issue_id(rc_entry_id, "")
        for issue_id in _barrier_issues(hass):
            if issue_id.startswith(prefix):
                async_delete_issue(hass, DOMAIN, issue_id)
        _cancel_entry_timers(hass, rc_entry_id)
    except Exception:
        _LOGGER.warning("Failed to clear Rental Control door code Repairs")


def unload_barrier_repairs(allocator: Any, rc_entry_id: str) -> None:
    """Report a disabled entry's barrier at once; drop an unloaded one's timer.

    The barrier itself stays: an unloaded entry's codes are still on its lock.
    """
    hass: Any = getattr(allocator, "hass", None)
    if not isinstance(getattr(hass, "data", None), dict):
        return
    entry = hass.config_entries.async_get_entry(rc_entry_id)
    if entry is not None and entry.disabled_by is not None:
        sync_barrier_repairs(allocator)
        return
    try:
        _cancel_entry_timers(hass, rc_entry_id)
    except Exception:
        _LOGGER.warning("Failed to update Rental Control door code Repairs")


def _cancel_entry_timers(hass: HomeAssistant, rc_entry_id: str) -> None:
    """Cancel the pending delayed Repairs of one entry."""
    timers = hass.data.get(_TIMERS_KEY)
    if not isinstance(timers, _GraceTimers):
        return
    prefix = barrier_issue_id(rc_entry_id, "")
    for issue_id in [i for i in timers.pending if i.startswith(prefix)]:
        timers.pending.pop(issue_id)()


def _timers(hass: HomeAssistant) -> _GraceTimers:
    """Return the grace timers of ``hass``, cancelled when it stops."""
    timers = hass.data.get(_TIMERS_KEY)
    if not isinstance(timers, _GraceTimers):
        timers = hass.data[_TIMERS_KEY] = _GraceTimers()
    if getattr(hass, "is_stopping", False) is True:
        timers.stopping = True
    if timers.stop_unsub is None and not timers.stopping:

        @callback
        def _cancel_all(_event: Event) -> None:
            """Cancel every pending delayed Repair and schedule no more."""
            timers.stopping = True
            for cancel in timers.pending.values():
                cancel()
            timers.pending.clear()

        timers.stop_unsub = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, _cancel_all
        )
    return timers


def _barrier_issues(hass: HomeAssistant) -> dict[str, Any]:
    """Return this domain's open barrier Repairs by ID."""
    return {
        issue_id: issue
        for (issue_domain, issue_id), issue in async_get_issue_registry(
            hass
        ).issues.items()
        if issue_domain == DOMAIN and issue_id.startswith(ADOPTION_BARRIER_ISSUE_PREFIX)
    }


def _sync(hass: HomeAssistant, barriers: dict[str, str]) -> None:
    """Reconcile the issue registry and grace timers with ``barriers``."""
    get_entry = hass.config_entries.async_get_entry
    current = {
        barrier_issue_id(rc_entry_id, lock_key): (rc_entry_id, lock_key, entry)
        for rc_entry_id, lock_key in barriers.items()
        if (entry := get_entry(rc_entry_id)) is not None
    }
    timers = _timers(hass)
    for issue_id in [i for i in timers.pending if i not in current]:
        timers.pending.pop(issue_id)()
    issues = _barrier_issues(hass)
    for issue_id in issues:
        if issue_id not in current:
            async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, (rc_entry_id, lock_key, entry) in current.items():
        # A Repair restored after a restart is inactive and waits out grace.
        shown = issue_id in issues and issues[issue_id].active
        if timers.stopping:
            continue
        if shown or entry.disabled_by is not None:
            if (cancel := timers.pending.pop(issue_id, None)) is not None:
                cancel()
            _create(hass, issue_id, rc_entry_id, lock_key)
        elif issue_id not in timers.pending:
            timers.pending[issue_id] = async_call_later(
                hass,
                BARRIER_REPAIR_GRACE_SECONDS,
                _grace_expired(hass, timers, issue_id, rc_entry_id, lock_key),
            )


def _grace_expired(
    hass: HomeAssistant,
    timers: _GraceTimers,
    issue_id: str,
    rc_entry_id: str,
    lock_key: str,
) -> Any:
    """Return the timer action raising a Repair whose barrier outlived grace."""

    @callback
    def _expired(_now: datetime) -> None:
        """Raise the Repair if the same barrier is still there."""
        timers.pending.pop(issue_id, None)
        from .singleton import get_allocator

        allocator = get_allocator(hass)
        entry = hass.config_entries.async_get_entry(rc_entry_id)
        if (
            not timers.stopping
            and allocator is not None
            and allocator._readoption_barriers.get(rc_entry_id) == lock_key
            and entry is not None
            and entry.disabled_by is None
            and entry.state is ConfigEntryState.LOADED
        ):
            _create(hass, issue_id, rc_entry_id, lock_key)

    return _expired


def _create(
    hass: HomeAssistant, issue_id: str, rc_entry_id: str, lock_key: str
) -> None:
    """Raise or refresh one barrier Repair."""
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
    "BARRIER_REPAIR_GRACE_SECONDS",
    "barrier_issue_id",
    "dismiss_barrier_repairs",
    "sync_barrier_repairs",
    "unload_barrier_repairs",
]
