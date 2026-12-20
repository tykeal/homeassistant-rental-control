# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Raise a Repair when a due guest's door code stays off the lock."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt
import pytest

from custom_components.rental_control.allocator import recovery
from custom_components.rental_control.allocator import singleton
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers import door_code_alerts
from custom_components.rental_control.reconciliation import ActionKind

_ENTRY = "door-code-entry"
_SLOT = 12


def _coordinator(hass: Any) -> Any:
    """Return a coordinator whose lock has not confirmed any code."""
    return SimpleNamespace(
        hass=hass,
        _entry_id=_ENTRY,
        _observed_slot_codes={},
        event_overrides=SimpleNamespace(_set_refusals={}),
    )


def _reservation(starts_in: timedelta, identity: str = "guest") -> Any:
    """Return a reservation starting ``starts_in`` from now for two days."""
    start = dt.now() + starts_in
    return SimpleNamespace(
        identity_key=identity,
        slot_code="1234",
        buffered_start=start,
        buffered_end=start + timedelta(2),
    )


def _refresh(coordinator: Any, reservations: dict[str, Any]) -> Any:
    """Run one refresh's update with every reservation planned at ``_SLOT``."""
    plan = SimpleNamespace(selected=dict.fromkeys(reservations, _SLOT))
    door_code_alerts.update(coordinator, plan, reservations)
    return ir.async_get(coordinator.hass).async_get_issue(
        DOMAIN, door_code_alerts.issue_id(_ENTRY, _SLOT)
    )


async def test_repair_raised_after_two_refreshes_and_cleared(hass) -> None:
    """Two refreshes without the code raise it; confirmation deletes it."""
    coordinator = _coordinator(hass)
    coordinator.event_overrides._set_refusals[(_SLOT, "set")] = "target_not_free"
    guest = {"guest": _reservation(timedelta(hours=2))}

    assert _refresh(coordinator, guest) is None
    issue = _refresh(coordinator, guest)

    assert issue is not None
    assert issue.translation_key == "door_code_missing"
    assert issue.translation_placeholders == {
        "entry_name": f"unnamed entry {_ENTRY[:8]}",
        "slot": str(_SLOT),
        "reason": "target_not_free",
    }
    # Repeated refreshes keep one Repair, not a growing set.
    assert _refresh(coordinator, guest) is not None
    assert len(ir.async_get(hass).issues) == 1
    # A different code still in the slot is not this guest's code.
    coordinator._observed_slot_codes["guest"] = (_SLOT, "9876")
    assert _refresh(coordinator, guest) is not None
    coordinator._observed_slot_codes["guest"] = (_SLOT, "1234")
    assert _refresh(coordinator, guest) is None
    coordinator._observed_slot_codes.clear()
    assert _refresh(coordinator, guest) is None


async def test_repair_only_for_due_reservations(hass) -> None:
    """A far-off stay never alerts; one that stops being due is cleared."""
    coordinator = _coordinator(hass)
    later = {"guest": _reservation(timedelta(days=3))}
    assert _refresh(coordinator, later) is None
    assert _refresh(coordinator, later) is None

    due = {"guest": _reservation(timedelta(hours=-1))}
    _refresh(coordinator, due)
    assert _refresh(coordinator, due) is not None
    assert _refresh(coordinator, {}) is None
    # A new reservation in the slot starts its own count.
    _refresh(coordinator, due)
    assert _refresh(coordinator, {"next": _reservation(timedelta(0), "next")}) is None

    door_code_alerts.forget_entry(hass, _ENTRY)
    assert not ir.async_get(hass).issues


async def test_prune_expires_repair_without_counting(hass) -> None:
    """A skipped refresh still expires a Repair once its stay has ended."""
    coordinator = _coordinator(hass)
    guest = {"guest": _reservation(timedelta(hours=-1))}
    _refresh(coordinator, guest)
    assert _refresh(coordinator, guest) is not None
    coordinator._latest_res_by_key = guest
    door_code_alerts.prune(coordinator)
    assert ir.async_get(hass).issues

    coordinator._latest_res_by_key = {"guest": _reservation(timedelta(days=-3))}
    door_code_alerts.prune(coordinator)

    assert not ir.async_get(hass).issues


async def test_no_repair_while_adoption_gate_blocks(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adoption notice covers the gate; counting starts once it lifts."""
    allocator = SimpleNamespace(_pending_adoption=set(), _readoption_barriers={})
    blocked = {"siblings": False}
    monkeypatch.setattr(singleton, "get_allocator", lambda _hass: allocator)
    monkeypatch.setattr(
        recovery, "adoption_blocks", lambda _alloc, _entry: blocked["siblings"]
    )
    coordinator = _coordinator(hass)
    guest = {"guest": _reservation(timedelta(hours=2))}

    _refresh(coordinator, guest)
    assert _refresh(coordinator, guest) is not None
    for gate in ("pending", "readoption", "siblings"):
        allocator._pending_adoption = {_ENTRY} if gate == "pending" else set()
        allocator._readoption_barriers = (
            {_ENTRY: "lock"} if gate == "readoption" else {}
        )
        blocked["siblings"] = gate == "siblings"
        for _ in range(3):
            assert _refresh(coordinator, guest) is None

    blocked["siblings"] = False
    assert _refresh(coordinator, guest) is None
    assert _refresh(coordinator, guest) is not None


async def test_prune_clears_repair_while_adoption_gate_blocks(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh skipped before reconciliation still drops a gated Repair."""
    allocator = SimpleNamespace(_pending_adoption=set(), _readoption_barriers={})
    monkeypatch.setattr(singleton, "get_allocator", lambda _hass: allocator)
    monkeypatch.setattr(recovery, "adoption_blocks", lambda _alloc, _entry: False)
    coordinator = _coordinator(hass)
    guest = {"guest": _reservation(timedelta(hours=-1))}
    coordinator._latest_res_by_key = guest
    _refresh(coordinator, guest)
    assert _refresh(coordinator, guest) is not None

    allocator._pending_adoption = {_ENTRY}
    door_code_alerts.prune(coordinator)

    assert not ir.async_get(hass).issues
    allocator._pending_adoption = set()
    assert _refresh(coordinator, guest) is None
    assert _refresh(coordinator, guest) is not None


async def test_refused_clear_raises_repair_for_overflowed_guest(hass) -> None:
    """A due guest left without a slot by a refused clear gets a Repair."""
    coordinator = _coordinator(hass)
    refusals = coordinator.event_overrides._set_refusals
    refusals[(_SLOT, "clear")] = "capability_unavailable"
    # An earlier refused write to the slot does not mask the refused clear.
    refusals[(_SLOT, "set")] = "target_not_free"
    guests = {
        "later": _reservation(timedelta(days=3), "later"),
        "guest": _reservation(timedelta(hours=2)),
    }
    overflow = dict.fromkeys(guests, "full")
    issue_id = door_code_alerts.issue_id(_ENTRY, _SLOT)
    # A cached refusal of a slot the plan no longer clears blames nothing.
    idle = SimpleNamespace(selected={}, overflow=overflow, actions=[])
    for _ in range(3):
        door_code_alerts.update(coordinator, idle, guests)
    assert not ir.async_get(hass).issues
    clear = SimpleNamespace(slot=_SLOT, kind=ActionKind.CLEAR)
    plan = SimpleNamespace(selected={}, overflow=overflow, actions=[clear])

    door_code_alerts.update(coordinator, plan, guests)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    door_code_alerts.update(coordinator, plan, guests)
    door_code_alerts.update(coordinator, plan, guests)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and len(ir.async_get(hass).issues) == 1
    placeholders = issue.translation_placeholders or {}
    assert placeholders.get("reason") == "clear_capability_unavailable"
    refusals.clear()
    door_code_alerts.update(coordinator, plan, guests)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
