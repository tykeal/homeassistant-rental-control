# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Planner tests for registry code ownership and ended stays."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from types import SimpleNamespace

from custom_components.rental_control.reconciliation import ActionKind
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.reconciliation import compute_desired_plan
from custom_components.rental_control.reconciliation.desired_ownership import (
    owner_safe_pairs,
)

NOW = datetime(2026, 7, 10, 15, tzinfo=timezone.utc)


def _at(day: int, hour: int) -> datetime:
    """Return a UTC July 2026 datetime."""
    return datetime(2026, 7, day, hour, tzinfo=timezone.utc)


def _res(
    key: str,
    name: str,
    start: datetime,
    end: datetime,
    code: str | None,
    **kwargs: object,
) -> Reservation:
    """Return a reservation whose buffered window equals its stay."""
    return Reservation(key, start, end, start, end, key, name, name, code, **kwargs)  # type: ignore[arg-type]


def _slot(
    slot: int,
    res: Reservation | None = None,
    *,
    code: str | None = None,
    owners: frozenset[str] = frozenset(),
    window: tuple[datetime, datetime] | None = None,
    name: str | None = None,
    persisted: str | None = None,
) -> ManagedSlot:
    """Return a managed slot showing *res* or a free slot."""
    if res is None and code is None:
        return ManagedSlot(slot, True, SlotStatus.FREE, actual_code_present=False)
    start, end = window or (res.buffered_start, res.buffered_end)  # type: ignore[union-attr]
    return ManagedSlot(
        slot,
        True,
        SlotStatus.OCCUPIED,
        actual_name=name or res.display_slot_name,  # type: ignore[union-attr]
        actual_code=code or res.slot_code,  # type: ignore[union-attr]
        actual_code_present=True,
        actual_start=start,
        actual_end=end,
        date_range_enabled=True,
        enabled=True,
        persisted_identity_key=persisted,
        code_owner_keys=owners,
    )


def _plan(reservations: list[Reservation], slots: list[ManagedSlot]):  # type: ignore[no-untyped-def]
    """Compute the desired plan at ``NOW``."""
    return compute_desired_plan(
        reservations=reservations,
        managed_slots=slots,
        max_events=len(slots),
        plan_id="ownership",
        generated_at=NOW,
    )


def _actions(plan) -> dict[int, tuple[ActionKind, str | None]]:  # type: ignore[no-untyped-def]
    """Return plan actions keyed by slot."""
    return {action.slot: (action.kind, action.identity_key) for action in plan.actions}


def test_ended_stay_releases_slot_to_upcoming_guest() -> None:
    """An ended, unmarked stay neither takes a slot nor reuses its code."""
    ended = _res("b1", "Guest A", _at(7, 16), _at(10, 11), "1111")
    current = _res("b2", "Guest A", _at(10, 16), _at(13, 11), "1111")
    c = _res("c", "Guest C", _at(11, 16), _at(12, 11), "3333")
    d = _res("d", "Guest D", _at(12, 16), _at(13, 11), "4444")
    e = _res("e", "Guest E", _at(14, 16), _at(15, 11), "5555")
    slots = [
        _slot(16),
        _slot(17, c, owners=frozenset({"c"})),
        _slot(18, d, owners=frozenset({"d"})),
        _slot(19, current, owners=frozenset({"b1", "b2"}), persisted="b2"),
    ]

    plan = _plan([ended, current, c, d, e], slots)

    assert plan.selected == {"b2": 19, "c": 17, "d": 18, "e": 16}
    assert "b1" not in plan.overflow
    assert _actions(plan) == {16: (ActionKind.SET, "e")}


def test_code_owner_outranks_name_and_persisted_identity() -> None:
    """Swapped same-name slots and a stale store row follow code ownership."""
    p = _res("p", "Guest P", _at(11, 16), _at(13, 11), "2222")
    q = _res("q", "Guest P", _at(13, 16), _at(15, 11), "6666")
    r = _res("r", "Guest R", _at(12, 16), _at(14, 11), "7777")
    s = _res("s", "Guest S", _at(11, 16), _at(12, 11), "8888")
    slots = [
        _slot(11, q, owners=frozenset({"q"}), window=(p.start, p.end), persisted="r"),
        _slot(12),
        _slot(13, p, owners=frozenset({"p"}), window=(q.start, q.end)),
        _slot(14, s, owners=frozenset({"s"})),
    ]

    plan = _plan([p, q, r, s], slots)

    assert plan.selected == {"p": 13, "q": 11, "r": 12, "s": 14}
    assert _actions(plan) == {
        11: (ActionKind.UPDATE_TIMES, "q"),
        12: (ActionKind.SET, "r"),
        13: (ActionKind.UPDATE_TIMES, "p"),
    }


def test_codeless_stay_cannot_hold_slot_owned_by_selected_guest() -> None:
    """A codeless stay does not occupy a slot holding a live owner's code."""
    q = _res("q", "Guest Q", _at(13, 16), _at(15, 11), "6666")
    r = _res("r", "Guest R", _at(12, 16), _at(14, 11), None)
    slots = [
        _slot(11, q, owners=frozenset({"q"}), persisted="r"),
        _slot(12),
    ]

    plan = _plan([q, r], slots)

    assert plan.selected == {"q": 11}
    assert plan.overflow == {"r": "code_unavailable"}
    assert plan.actions == []


def test_future_same_name_stays_keep_their_own_codes() -> None:
    """Back-to-back future stays keep the slots holding their codes."""
    first = _res("b1", "Guest A", _at(12, 16), _at(14, 11), "1111")
    second = _res("b2", "Guest A", _at(14, 16), _at(16, 11), "2222")
    slots = [
        _slot(18, first, owners=frozenset({"b1"}), window=(second.start, second.end)),
        _slot(19, second, owners=frozenset({"b2"}), window=(first.start, first.end)),
    ]

    plan = _plan([first, second], slots)

    assert plan.selected == {"b1": 18, "b2": 19}
    assert {kind for kind, _key in _actions(plan).values()} == {ActionKind.UPDATE_TIMES}


def test_single_booking_without_ledger_keeps_name_match() -> None:
    """Without registry owners the existing name match is unchanged."""
    res = _res("a", "Guest A", _at(11, 16), _at(13, 11), "1111")

    plan = _plan([res], [_slot(1), _slot(2, res)])

    assert plan.selected == {"a": 2}
    assert plan.actions == []


def test_ended_stay_without_tracking_is_cleared() -> None:
    """An ended, unprotected stay's slot is cleared as stale."""
    res = _res("a", "Guest A", _at(7, 16), _at(10, 11), "1111")

    plan = _plan([res], [_slot(1, res, owners=frozenset({"a"}))])

    assert plan.selected == {}
    assert _actions(plan) == {1: (ActionKind.CLEAR, None)}


def test_ended_but_checked_in_stay_keeps_its_slot() -> None:
    """A protected guest past the buffered end keeps the slot."""
    res = _res(
        "a",
        "Guest A",
        _at(7, 16),
        NOW - timedelta(hours=1),
        "1111",
        protected_active=True,
    )

    plan = _plan([res], [_slot(1, res, owners=frozenset({"a"}))])

    assert plan.selected == {"a": 1}
    assert plan.actions == []


def test_code_present_elsewhere_is_not_programmed_twice() -> None:
    """A code already in another slot is never planned into a free slot."""
    first = _res("b1", "Guest A", _at(11, 16), _at(12, 11), "1111")
    second = _res("b2", "Guest A", _at(12, 16), _at(14, 11), "1111")
    slots = [_slot(1), _slot(2, second, owners=frozenset({"b1", "b2"}))]

    plan = _plan([first, second], slots)

    assert plan.selected == {"b2": 2}
    assert plan.overflow == {"b1": "code_in_other_slot"}
    assert all(action.kind is not ActionKind.SET for action in plan.actions)


def test_foreign_owned_code_collision_still_gets_a_free_slot() -> None:
    """A preferred code colliding with another owner's slot is still planned.

    The allocator remaps the colliding preferred code, so the guest must
    not be held back from a free slot before allocation runs.
    """
    guest = _res("a", "Guest A", _at(11, 16), _at(12, 11), "1111")
    other = _res("x", "Guest X", _at(11, 16), _at(12, 11), "1111")
    slots = [_slot(1), _slot(2, other, owners=frozenset({"x"}))]

    plan = _plan([guest], slots)

    assert plan.selected == {"a": 1}
    assert "a" not in plan.overflow


def test_jointly_owned_slot_is_not_paired_to_a_non_owner() -> None:
    """A same-name non-owner whose dates match takes a free slot instead."""
    p = _res("p", "Guest P", _at(11, 16), _at(12, 11), "2222")
    q = _res("q", "Guest P", _at(12, 16), _at(13, 11), "3333")
    r = _res("r", "Guest P", _at(13, 16), _at(14, 11), "4444")
    slots = [
        _slot(1),
        _slot(2, p, owners=frozenset({"p", "q"}), window=(r.start, r.end)),
        _slot(3),
    ]

    plan = _plan([p, q, r], slots)

    assert plan.selected["r"] != 2
    assert plan.selected.get("p") == 2 or plan.selected.get("q") == 2
    assert "r" not in plan.overflow


def test_codeless_overflow_cannot_hold_a_jointly_owned_slot() -> None:
    """A codeless overflow stay's stale row does not keep an owned slot."""
    p = _res("p", "Guest P", _at(11, 16), _at(12, 11), "2222")
    q = _res("q", "Guest P", _at(12, 16), _at(13, 11), "3333")
    r = _res("r", "Guest R", _at(13, 16), _at(14, 11), None)
    slots = [
        _slot(1),
        _slot(2, p, owners=frozenset({"p", "q"}), name="Guest R", persisted="r"),
    ]

    plan = _plan([p, q, r], slots)

    assert set(plan.selected) == {"p", "q"}
    assert plan.selected["p"] == 2 or plan.selected["q"] == 2


def test_owner_safe_pairs_never_reuses_a_paired_owner() -> None:
    """An owner already safely paired is not handed a second slot."""
    p = _res("p", "Guest P", _at(11, 16), _at(12, 11), "2222")
    q = _res("q", "Guest P", _at(12, 16), _at(13, 11), "3333")
    joint = _slot(1, p, owners=frozenset({"q", "r"}))
    plain = _slot(2, q)
    state = SimpleNamespace(live_keys={"p", "q", "r"})

    pairs = owner_safe_pairs(state, [(joint, p), (plain, q)], [q])  # type: ignore[arg-type]

    assert pairs == [(plain, q)]
