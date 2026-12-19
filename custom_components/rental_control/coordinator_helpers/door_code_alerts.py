# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Repairs for guests whose door code has not reached the lock.

A reservation that is under way, or starts within the next day, and
holds a planned slot must find its code on the lock. When the slot's
read does not confirm the code for ``MISSING_REFRESHES`` refreshes in a
row, a Repair names the entry, the slot and the last refusal reason,
and never the guest or the code. It is deleted as soon as the code is
confirmed, the reservation stops being due or the slot passes to
another reservation.

While the shared allocator's adoption gate withholds codes from the
entry, no refresh counts and no Repair is kept: the adoption pending
notification already explains why codes are not written, and the count
starts afresh once the gate lifts.

A due guest left without a slot while the clear of a managed slot is
refused is counted against that slot instead, so the refused clear's
reason reaches the operator even though no slot was planned for them.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import logging
from typing import Any
from typing import Final

from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.util import dt

from ..allocator.entry_info import config_entry
from ..allocator.entry_info import entry_name
from ..const import DOMAIN
from ..reconciliation import ActionKind

DOOR_CODE_MISSING_PREFIX: Final = "door_code_missing_"
MISSING_REFRESHES: Final = 2
DUE_WITHIN: Final = timedelta(hours=24)
_LOGGER = logging.getLogger(__name__)

_STREAKS_KEY: Final = f"{DOMAIN}_door_code_streaks"
_CLEAR_KINDS: Final = {ActionKind.CLEAR, ActionKind.RETRY_CLEAR, ActionKind.RESET}


def _streaks(hass: Any) -> dict[str, dict[int, tuple[str, int]]]:
    """Return per entry: slot -> (reservation identity, unconfirmed refreshes)."""
    streaks: dict[str, dict[int, tuple[str, int]]]
    streaks = hass.data.setdefault(_STREAKS_KEY, {})
    return streaks


def issue_id(entry_id: str, slot: int) -> str:
    """Return the Repair ID of one entry's slot."""
    return f"{DOOR_CODE_MISSING_PREFIX}{entry_id}_{slot}"


def update(coordinator: Any, plan: Any, res_by_key: dict[str, Any]) -> None:
    """Count each due slot's unconfirmed refreshes, raising or clearing Repairs."""
    hass, entry_id = coordinator.hass, coordinator._entry_id
    try:
        if _adoption_gated(hass, entry_id):
            _clear_entry(hass, entry_id)
            return
        now = dt.now()
        due = {
            slot: identity
            for identity, slot in plan.selected.items()
            if _is_due(res_by_key.get(identity), now)
            and not _confirmed(coordinator, res_by_key[identity], slot)
        }
        blocked = _blocked_by_clears(coordinator, plan, res_by_key, now, due)
        due.update(blocked)
        streaks = _streaks(hass).setdefault(entry_id, {})
        for slot in set(streaks) - set(due):
            _clear(hass, entry_id, slot)
        for slot, identity in due.items():
            previous = streaks.get(slot)
            if previous is not None and previous[0] != identity:
                _clear(hass, entry_id, slot)
                previous = None
            count = 1 if previous is None else previous[1] + 1
            streaks[slot] = (identity, count)
            if count >= MISSING_REFRESHES:
                _raise(coordinator, slot, clear_first=slot in blocked)
    except Exception:
        _LOGGER.warning("Failed to update Rental Control door code Repairs")


def prune(coordinator: Any) -> None:
    """Clear Repairs of reservations no longer due, counting no refresh.

    Every refresh runs it before any gate, so a Repair still expires
    while the lock cannot be programmed or reconciliation fails, and
    every Repair of an entry the adoption gate blocks is cleared.
    """
    hass, entry_id = coordinator.hass, coordinator._entry_id
    if not isinstance(getattr(hass, "data", None), dict):
        return
    try:
        entries = hass.data.get(_STREAKS_KEY)
        streaks = entries.get(entry_id) if entries else None
        if not streaks:
            return
        if _adoption_gated(hass, entry_id):
            _clear_entry(hass, entry_id)
            return
        reservations = getattr(coordinator, "_latest_res_by_key", None) or {}
        now = dt.now()
        for slot, (identity, _count) in list(streaks.items()):
            if not _is_due(reservations.get(identity), now):
                _clear(hass, entry_id, slot)
    except Exception:
        _LOGGER.warning("Failed to update Rental Control door code Repairs")


def forget_entry(hass: Any, entry_id: str) -> None:
    """Delete every door code Repair of an unloaded or removed entry."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return
    streaks = data.get(_STREAKS_KEY)
    if not streaks:
        return
    for slot in list(streaks.get(entry_id) or ()):
        _clear(hass, entry_id, slot)
    streaks.pop(entry_id, None)
    if not streaks:
        data.pop(_STREAKS_KEY, None)


def _adoption_gated(hass: Any, entry_id: str) -> bool:
    """Return whether the allocator's adoption gate withholds the entry's codes."""
    from ..allocator import recovery
    from ..allocator.singleton import get_allocator

    allocator = get_allocator(hass)
    if allocator is None:
        return False
    return (
        entry_id in allocator._pending_adoption
        or entry_id in allocator._readoption_barriers
        or recovery.adoption_blocks(allocator, entry_id)
    )


def _blocked_by_clears(
    coordinator: Any,
    plan: Any,
    res_by_key: dict[str, Any],
    now: datetime,
    due: dict[int, str],
) -> dict[int, str]:
    """Pair due guests left without a slot with slots whose clear is refused.

    Only slots this plan still clears count; a cached refusal of a slot
    since emptied or reassigned no longer keeps anyone's code off the lock.
    """
    refusals = getattr(coordinator.event_overrides, "_set_refusals", None) or {}
    clearing = {
        action.slot
        for action in getattr(plan, "actions", None) or ()
        if action.kind in _CLEAR_KINDS
    }
    blocked = sorted(
        slot
        for slot, kind in refusals
        if kind == "clear"
        and slot in clearing
        and slot not in due
        and slot not in plan.selected.values()
    )
    waiting = sorted(
        (
            res_by_key[identity]
            for identity in getattr(plan, "overflow", None) or {}
            if _is_due(res_by_key.get(identity), now)
        ),
        key=lambda res: (res.buffered_start, res.identity_key),
    )
    return {slot: res.identity_key for slot, res in zip(blocked, waiting, strict=False)}


def _is_due(reservation: Any, now: datetime) -> bool:
    """Return whether the reservation is under way or starts within a day."""
    if reservation is None:
        return False
    start, end = reservation.buffered_start, reservation.buffered_end
    return bool(start <= now + DUE_WITHIN and end > now)


def _confirmed(coordinator: Any, reservation: Any, slot: int) -> bool:
    """Return whether the latest read shows the reservation's code in its slot.

    A different code left in the slot, such as one an unconfirmed
    replacement has not yet overwritten, does not count.
    """
    code = reservation.slot_code
    observed = coordinator._observed_slot_codes.get(reservation.identity_key)
    return bool(code) and observed == (slot, code)


def _raise(coordinator: Any, slot: int, *, clear_first: bool = False) -> None:
    """Create or refresh the slot's Repair with the last refusal reason."""
    hass, entry_id = coordinator.hass, coordinator._entry_id
    overrides = coordinator.event_overrides
    refusals = getattr(overrides, "_set_refusals", None) or {}
    async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry_id, slot),
        config_entry_id=(
            entry_id if config_entry(hass, entry_id) is not None else None
        ),
        is_fixable=False,
        is_persistent=False,
        issue_domain=DOMAIN,
        severity=IssueSeverity.WARNING,
        translation_key="door_code_missing",
        translation_placeholders={
            "entry_name": entry_name(hass, entry_id),
            "slot": str(slot),
            "reason": _reason(refusals, slot, clear_first=clear_first),
        },
    )


def _reason(
    refusals: dict[tuple[int, str], str], slot: int, *, clear_first: bool = False
) -> str:
    """Name the slot's refused write, else its refused clear, if any.

    For a guest counted against a slot whose clear is refused, that clear
    is what keeps the guest's code off the lock, so it is named first.
    """
    clear = refusals.get((slot, "clear"))
    if clear_first and clear is not None:
        return f"clear_{clear}"
    if (slot, "set") in refusals:
        return refusals[(slot, "set")]
    if clear is not None:
        return f"clear_{clear}"
    return "not_confirmed"


def _clear_entry(hass: Any, entry_id: str) -> None:
    """Forget every slot's streak of one entry and delete its Repairs."""
    for slot in list(_streaks(hass).get(entry_id, {})):
        _clear(hass, entry_id, slot)


def _clear(hass: Any, entry_id: str, slot: int) -> None:
    """Forget the slot's streak and delete its Repair."""
    _streaks(hass).get(entry_id, {}).pop(slot, None)
    async_delete_issue(hass, DOMAIN, issue_id(entry_id, slot))
