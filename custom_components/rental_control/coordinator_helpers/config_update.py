# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
"""Pure configuration-update decisions.

The coordinator shell parses the raw config entry (which requires Home
Assistant validators) and performs Store/entity side effects. This module
holds the pure decisions derived from a config change: whether overrides
are stale, whether buffers changed, and how to recover unbuffered times.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from enum import StrEnum
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..allocator.association_transactions import AssociationReplayState
from ..allocator.association_transactions import AssociationTransaction
from ..allocator.association_transactions import replay_association_chain
from ..allocator.associations import AssociationChange
from ..allocator.associations import AssociationTuple
from ..allocator.lock_link_transition import is_lock_switch
from ..const import CONF_ASSOCIATION_GENERATION
from ..const import CONF_ASSOCIATION_MODE
from ..const import CONF_ASSOCIATION_TRANSACTION_ID
from ..const import CONF_EXCLUDED_SLOTS
from ..const import CONF_LOCK_ENTRY
from ..const import CONF_PENDING_KEYMASTER_ENTRY_ID
from ..const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from ..helpers import shift_datetime_by_elapsed


class AssociationApplyState(StrEnum):
    """Sanitized outcome of committing and projecting an association change."""

    CONFIG_MISSING = "config_missing"
    CONFIG_CHANGED = "config_changed"
    INVALID_TARGET = "invalid_target"
    STORAGE_NOT_ACKNOWLEDGED = "storage_not_acknowledged"
    CONFIG_WRITE_SCHEDULED = "config_write_scheduled"
    CONFIG_ALREADY_CURRENT = "config_already_current"
    CONFIG_REPLAY_REQUIRED = "config_replay_required"


ConfigEntryUpdater = Callable[..., None]


def preserve_committed_association_tuple(
    config_data: Mapping[str, Any], option_data: Mapping[str, Any]
) -> dict[str, Any]:
    """Merge saved options while keeping the lock link from entry data.

    The lock link, its lock-name copy and a pending first-load link are
    written only by the flows and the lock-link reconcile, never as
    ordinary options, so they are copied from config-entry data.
    """
    merged = dict(option_data)
    for key in (
        CONF_VERIFIED_KEYMASTER_ENTRY_ID,
        CONF_ASSOCIATION_GENERATION,
        CONF_ASSOCIATION_TRANSACTION_ID,
        CONF_ASSOCIATION_MODE,
        CONF_LOCK_ENTRY,
        CONF_PENDING_KEYMASTER_ENTRY_ID,
    ):
        if key in config_data:
            merged[key] = config_data[key]
        else:
            merged.pop(key, None)
    return merged


def lock_link_projection(
    current: Mapping[str, Any], new: AssociationTuple, *, switch: bool
) -> dict[str, Any]:
    """Return entry data carrying a committed tuple.

    Any committed lock choice settles a pending first-load link. A switch
    leaves the old lock behind, so its slot exclusions go in the same
    update.
    """
    merged = new.merge_into_config(current)
    merged.pop(CONF_PENDING_KEYMASTER_ENTRY_ID, None)
    if switch:
        merged.pop(CONF_EXCLUDED_SLOTS, None)
    return merged


def project_lock_link(
    hass: HomeAssistant,
    rc_entry_id: str,
    old: AssociationTuple,
    new: AssociationTuple,
    *,
    entry_updater: ConfigEntryUpdater | None = None,
) -> AssociationApplyState:
    """Write one acknowledged lock-link tuple into its config entry."""
    entry = hass.config_entries.async_get_entry(rc_entry_id)
    if entry is None:
        return AssociationApplyState.CONFIG_REPLAY_REQUIRED
    if AssociationTuple.from_config(entry.data) != old:
        return AssociationApplyState.CONFIG_CHANGED
    updater = entry_updater or hass.config_entries.async_update_entry
    try:
        updater(
            entry,
            data=lock_link_projection(entry.data, new, switch=is_lock_switch(old, new)),
        )
    except Exception:
        return AssociationApplyState.CONFIG_REPLAY_REQUIRED
    return AssociationApplyState.CONFIG_WRITE_SCHEDULED


def _replay_is_switch(
    current: AssociationTuple | None, changes: list[AssociationChange]
) -> bool:
    """Return whether any not-yet-projected change in a chain is a switch."""
    applied = -1 if current is None else current.association_generation
    return any(
        is_lock_switch(change.old, change.new)
        for change in changes
        if change.new.association_generation > applied
    )


def replay_pending_association_transactions(
    hass: HomeAssistant,
    transactions: tuple[AssociationTransaction, ...],
    *,
    entry_updater: ConfigEntryUpdater | None = None,
    entry_ids: frozenset[str] | None = None,
) -> AssociationApplyState:
    """Replay exact recorded prior tuples without pretending to re-acknowledge.

    All affected entries are validated before any update. A tuple that is
    absent from the durable chain remains unresolved; unrelated config data
    and options are merged from the current in-memory entry.

    ``entry_ids`` limits the projection to those entries while generation
    order is still checked over the whole chain, so a deleted entry named
    elsewhere in the append-only chain cannot block another entry's replay.
    """
    changes_by_entry: dict[str, list[Any]] = {}
    seen_transactions: set[str] = set()
    previous_generation = 0
    for transaction in transactions:
        if (
            transaction.transaction_id in seen_transactions
            or transaction.generation <= previous_generation
        ):
            return AssociationApplyState.CONFIG_CHANGED
        seen_transactions.add(transaction.transaction_id)
        previous_generation = transaction.generation
        for change in transaction.changes:
            if entry_ids is not None and change.rc_entry_id not in entry_ids:
                continue
            changes_by_entry.setdefault(change.rc_entry_id, []).append(change)

    replay: list[tuple[ConfigEntry, AssociationTuple, bool]] = []
    changed = False
    for entry_id, changes in changes_by_entry.items():
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return AssociationApplyState.CONFIG_MISSING
        current = AssociationTuple.from_config(entry.data)
        state, target = replay_association_chain(current, tuple(changes))
        if state is AssociationReplayState.UNKNOWN or target is None:
            return AssociationApplyState.CONFIG_CHANGED
        if state is AssociationReplayState.REPLAY_PRIOR:
            changed = True
            replay.append((entry, target, _replay_is_switch(current, changes)))
    if not changed:
        return AssociationApplyState.CONFIG_ALREADY_CURRENT

    updater = entry_updater or hass.config_entries.async_update_entry
    try:
        for entry, target, switch in replay:
            current_entry = hass.config_entries.async_get_entry(entry.entry_id)
            if current_entry is None:
                return AssociationApplyState.CONFIG_REPLAY_REQUIRED
            updater(
                current_entry,
                data=lock_link_projection(current_entry.data, target, switch=switch),
            )
    except Exception:
        return AssociationApplyState.CONFIG_REPLAY_REQUIRED
    return AssociationApplyState.CONFIG_WRITE_SCHEDULED


def overrides_are_stale(
    overrides_missing: bool,
    lockname_changed: bool,
    max_events: int,
    previous_max_events: int,
    start_slot: int,
    previous_start_slot: int,
) -> bool:
    """Return whether the event-override map must be rebuilt."""
    return (
        overrides_missing
        or lockname_changed
        or max_events != previous_max_events
        or start_slot != previous_start_slot
    )


def buffer_changed(
    before: int,
    after: int,
    previous_before: int,
    previous_after: int,
) -> bool:
    """Return whether either code buffer value changed."""
    return before != previous_before or after != previous_after


def unbuffer_window(
    start: datetime,
    end: datetime,
    old_before: int,
    old_after: int,
) -> tuple[datetime, datetime]:
    """Reverse a previously-applied buffer to recover unbuffered times.

    Keymaster stores already-buffered datetimes. To re-apply a new buffer
    without double counting, the old buffer must first be reversed.
    """
    if old_before:
        start = shift_datetime_by_elapsed(start, timedelta(minutes=old_before))
    if old_after:
        end = shift_datetime_by_elapsed(end, -timedelta(minutes=old_after))
    return start, end
