# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Desired-plan planner and compatibility shim."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging

from .action_models import SlotAction
from .actions import classify_matched_desired_slot
from .desired_capacity import record_capacity_overflow
from .desired_capacity import retain_codeless_occupied_holds
from .desired_ownership import match_code_owned_slots
from .desired_ownership import match_jointly_owned_slots
from .desired_ownership import owner_safe_pairs
from .desired_request import DesiredPlanRequest as DesiredPlanRequest
from .desired_request import build_desired_plan_request as build_desired_plan_request
from .diagnostics import _build_plan_diagnostics_snapshot
from .enums import ActionKind
from .enums import SlotStatus
from .identity import _datetime_as_utc
from .identity import _reservation_name_key
from .ownership import code_in_other_slot
from .ownership import owned_by_other_live
from .ownership import stay_ended
from .pairing import _select_managed_subset
from .pairing import managed_physical_group
from .pairing import pair_managed_group
from .plan_models import DesiredPlan
from .plan_models import ManagedSlot
from .plan_models import PlannedSlot
from .plan_models import Reservation

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class DesiredPlanState:
    """Mutable phase state for desired-plan computation."""

    request: DesiredPlanRequest
    plan: DesiredPlan
    selected: list[Reservation]
    res_by_key: dict[str, Reservation]
    managed_by_slot: dict[int, ManagedSlot]
    matched_slots: dict[int, str]
    matched_reservations: set[str]
    duplicate_slots: set[int]
    occupied_matched_slots: set[int]
    live_keys: set[str]
    action_rows: list[
        tuple[ManagedSlot, ActionKind, str | None, str | None, str | None]
    ]


def select_eligible_reservations(
    reservations: list[Reservation],
    *,
    include_checked_out: bool = False,
    now: datetime | None = None,
) -> list[Reservation]:
    """Return reservations eligible for slot planning.

    A checked-out stay gives up its lock slot, so it is dropped by
    default. An entry without a lock has no slot to give up and keeps
    publishing the stay's code while the event is listed, so it passes
    ``include_checked_out=True``. When *now* is given, an unprotected
    stay whose buffered end has passed is dropped as well, even when
    check-in tracking never marked it checked out, so an ended stay
    neither holds a slot nor outranks an upcoming guest.
    """
    result: list[Reservation] = []
    for res in reservations:
        if not res.eligible:
            continue
        if res.checked_out and not include_checked_out:
            continue
        if stay_ended(res, now):
            continue
        if res.missing_count >= 3:
            continue
        result.append(res)
    return result


def select_desired_candidates(
    eligible: list[Reservation], max_events: int
) -> tuple[list[Reservation], list[Reservation], list[Reservation], int]:
    """Partition eligible reservations into selected and overflow groups."""
    protected = sorted(
        (res for res in eligible if res.protected_active),
        key=lambda res: (_datetime_as_utc(res.start), res.identity_key),
    )
    non_protected = [res for res in eligible if not res.protected_active]
    non_protected.sort(key=lambda res: (_datetime_as_utc(res.start), res.identity_key))
    remaining_capacity = max(0, max_events - len(protected))
    return (
        protected,
        non_protected[:remaining_capacity],
        non_protected[remaining_capacity:],
        remaining_capacity,
    )


def group_selected_by_stable_name(
    selected: list[Reservation],
) -> dict[str, list[Reservation]]:
    """Group selected reservations by normalized stable slot name."""
    selected_by_name: dict[str, list[Reservation]] = {}
    for res in selected:
        selected_by_name.setdefault(_reservation_name_key(res), []).append(res)
    for group in selected_by_name.values():
        group.sort(
            key=lambda res: (
                _datetime_as_utc(res.start),
                _datetime_as_utc(res.end),
                res.identity_key,
            )
        )
    return selected_by_name


def _record_matched_group(
    state: DesiredPlanState,
    desired_group: list[Reservation],
    pairs: list[tuple[ManagedSlot, Reservation]],
    duplicate_candidates: list[ManagedSlot],
) -> None:
    """Record matched pairs and duplicate physical slots for one group."""
    for ms, res in pairs:
        state.matched_slots[ms.slot] = res.identity_key
        state.matched_reservations.add(res.identity_key)
        state.duplicate_slots.discard(ms.slot)
        state.plan.diagnostics.setdefault("stable_name_matches", {})[ms.slot] = {
            "identity_key": res.identity_key,
            "slot_name": res.slot_name,
        }
    for extra_ms in duplicate_candidates:
        state.duplicate_slots.add(extra_ms.slot)
        _LOGGER.warning(
            "Duplicate physical slot-name match in slot %d; non-canonical duplicate will reset",
            extra_ms.slot,
        )


def match_existing_managed_slots(state: DesiredPlanState) -> None:
    """Preserve stable-name and persisted-identity matches for occupied slots."""
    match_code_owned_slots(state)
    occupied = [
        ms
        for ms in state.managed_by_slot.values()
        if ms.status in {SlotStatus.OCCUPIED, SlotStatus.PHANTOM}
    ]
    for desired_group in group_selected_by_stable_name(state.selected).values():
        desired_group = [
            res
            for res in desired_group
            if res.identity_key not in state.matched_reservations
        ]
        if not desired_group:
            continue
        group_keys = {res.identity_key for res in desired_group}
        candidates = [
            ms
            for ms in occupied
            if not owned_by_other_live(ms, state.live_keys, group_keys)
        ]
        physical = managed_physical_group(
            desired_group, candidates, state.matched_slots
        )
        if not physical:
            continue
        extras: list[ManagedSlot] = []
        if len(desired_group) > 1 and len(physical) > len(desired_group):
            canonical = _select_managed_subset(physical, desired_group)
            canonical_slots = {ms.slot for ms in canonical}
            extras = [ms for ms in physical if ms.slot not in canonical_slots]
            physical = canonical
        pairs, remaining_physical, remaining_desired = pair_managed_group(
            physical, desired_group
        )
        duplicates = [*remaining_physical[len(remaining_desired) :], *extras]
        pairs = owner_safe_pairs(state, pairs, remaining_desired)
        _record_matched_group(state, desired_group, pairs, duplicates)
    match_jointly_owned_slots(state)
    state.occupied_matched_slots = set(state.matched_slots)


def assign_unmatched_reservations(state: DesiredPlanState) -> None:
    """Assign unmatched reservations to matched or confirmed-free slots."""
    free_slots = sorted(
        ms.slot for ms in state.managed_by_slot.values() if ms.status is SlotStatus.FREE
    )
    for res in state.selected:
        if res.identity_key in state.matched_reservations:
            slot = next(
                (
                    slot
                    for slot, key in state.matched_slots.items()
                    if key == res.identity_key
                ),
                None,
            )
            if slot is not None:
                state.plan.selected[res.identity_key] = slot
                continue
        if res.slot_code is None:
            state.plan.overflow[res.identity_key] = "code_unavailable"
            _LOGGER.warning(
                "Overflow: reservation has no available code for assignment"
            )
            continue
        if code_in_other_slot(
            state.managed_by_slot.values(), res.slot_code, res.identity_key
        ):
            state.plan.overflow[res.identity_key] = "code_in_other_slot"
            _LOGGER.warning(
                "Overflow: reservation code is already programmed in another slot"
            )
            continue
        if free_slots:
            slot = free_slots.pop(0)
            state.plan.selected[res.identity_key] = slot
            state.matched_slots[slot] = res.identity_key
        else:
            state.plan.overflow[res.identity_key] = "no_empty_slot"
            _LOGGER.warning("Overflow: no confirmed-empty managed slot is available")


def _discard_expired_slot_matches(state: DesiredPlanState) -> None:
    """Detach stale matches so occupied slots go through the existing clear path."""
    now = _datetime_as_utc(state.request.generated_at)
    for slot, identity_key in list(state.matched_slots.items()):
        ms = state.managed_by_slot[slot]
        if (
            ms.status is not SlotStatus.OCCUPIED
            or ms.date_range_enabled is not True
            or ms.actual_start is None
            or ms.actual_end is None
            or not (
                _datetime_as_utc(ms.actual_start)
                < _datetime_as_utc(ms.actual_end)
                <= now
            )
        ):
            continue
        res = state.res_by_key[identity_key]
        if identity_key in ms.code_owner_keys and (
            res.protected_active
            or (
                _datetime_as_utc(res.buffered_start)
                <= now
                < _datetime_as_utc(res.buffered_end)
                and classify_matched_desired_slot(ms, res)[0] is ActionKind.UPDATE_TIMES
            )
        ):
            continue
        del state.matched_slots[slot]
        state.matched_reservations.discard(identity_key)
        state.occupied_matched_slots.discard(slot)


def _classify_slot(
    state: DesiredPlanState, ms: ManagedSlot, desired_key: str | None
) -> tuple[ActionKind, str | None, str | None]:
    """Return action, pending reason, and reason for a managed slot."""
    if ms.status is SlotStatus.PENDING_CLEAR:
        if ms.persisted_identity_key in state.plan.protected:
            return ActionKind.BLOCKED, "protected_active_pending_clear", None
        return ActionKind.RETRY_CLEAR, ms.blocked_reason or "pending_clear", None
    if ms.status is SlotStatus.UNKNOWN:
        return ActionKind.BLOCKED, ms.blocked_reason or "unreadable", None
    if ms.status is SlotStatus.BLOCKED:
        return ActionKind.BLOCKED, ms.blocked_reason or "blocked", None
    desired_res = state.res_by_key.get(desired_key) if desired_key is not None else None
    if desired_key is not None:
        if ms.status is SlotStatus.FREE:
            if desired_res is not None and desired_res.slot_code is not None:
                return ActionKind.SET, None, None
            return ActionKind.NOOP, None, "code_unavailable"
        if ms.slot in state.occupied_matched_slots:
            action, reason = classify_matched_desired_slot(ms, desired_res)
            return action, None, reason
        return ActionKind.BLOCKED, "desired_slot_not_matched", None
    if ms.slot in state.duplicate_slots and ms.slot not in state.matched_slots:
        return ActionKind.CLEAR, None, "duplicate_non_canonical"
    if desired_key is None:
        if ms.status is SlotStatus.FREE:
            return ActionKind.NOOP, None, None
        return (
            ActionKind.CLEAR,
            None,
            "phantom" if ms.status is SlotStatus.PHANTOM else "stale",
        )
    return ActionKind.CLEAR, None, "mis_assigned"


def classify_desired_plan_slots(state: DesiredPlanState) -> None:
    """Classify each managed slot and capture action rows in slot order."""
    slot_to_identity = {slot: key for key, slot in state.plan.selected.items()}
    for ms in sorted(state.managed_by_slot.values(), key=lambda item: item.slot):
        desired_key = slot_to_identity.get(ms.slot)
        action, pending_reason, reason = _classify_slot(state, ms, desired_key)
        ms.desired_identity_key = desired_key
        state.plan.slots[ms.slot] = PlannedSlot(
            slot=ms.slot,
            desired_identity_key=desired_key,
            actual_classification=ms.status.value,
            action=action,
            pending_reason=pending_reason or reason,
            retry_count=ms.retry_count,
            last_error=ms.last_error,
        )
        state.action_rows.append((ms, action, reason, pending_reason, desired_key))


def assemble_desired_actions(state: DesiredPlanState) -> None:
    """Append non-NOOP actions preserving legacy slot order and metadata."""
    for ms, action, reason, pending_reason, desired_key in state.action_rows:
        if action is ActionKind.NOOP:
            continue
        state.plan.actions.append(
            SlotAction(
                kind=action,
                slot=ms.slot,
                identity_key=desired_key,
                reason=reason or pending_reason,
                desired_id=desired_key,
                matched_by="name_exact"
                if ms.slot in state.occupied_matched_slots
                else "none",
                requires_confirmed_empty=action
                in {ActionKind.SET, ActionKind.OVERWRITE_MANUAL_CHANGE},
                preflight_read=action
                in {
                    ActionKind.SET,
                    ActionKind.CLEAR,
                    ActionKind.RETRY_CLEAR,
                    ActionKind.OVERWRITE_MANUAL_CHANGE,
                },
            )
        )


def build_desired_diagnostics(state: DesiredPlanState) -> None:
    """Populate desired-plan diagnostics from the completed plan."""
    req = state.request
    state.plan.diagnostics = _build_plan_diagnostics_snapshot(
        state.plan,
        req.reservations,
        req.max_events,
        entry_id=req.entry_id,
        lockname=req.lockname,
        start_slot=req.start_slot,
    )


def _compute_desired_plan_from_request(req: DesiredPlanRequest) -> DesiredPlan:
    """Compute a desired plan from a validated request."""
    plan = DesiredPlan(plan_id=req.plan_id, generated_at=req.generated_at)
    eligible = select_eligible_reservations(req.reservations, now=req.generated_at)
    protected, selected_np, overflow, capacity = select_desired_candidates(
        eligible, req.max_events
    )
    overflow_ranks = {
        res.identity_key: capacity + rank_offset + 1
        for rank_offset, res in enumerate(overflow)
    }
    selected_np, overflow, retained_holds = retain_codeless_occupied_holds(
        selected_np, overflow, req.managed_slots, protected
    )
    selected = sorted(
        [*protected, *selected_np],
        key=lambda res: (
            0 if res.protected_active else 1,
            _datetime_as_utc(res.start),
            res.identity_key,
        ),
    )
    plan.protected = {res.identity_key for res in protected}
    record_capacity_overflow(plan, overflow, capacity, overflow_ranks)
    state = DesiredPlanState(
        request=req,
        plan=plan,
        selected=selected,
        res_by_key={res.identity_key: res for res in req.reservations},
        managed_by_slot={ms.slot: ms for ms in req.managed_slots if ms.managed},
        matched_slots=retained_holds.copy(),
        matched_reservations=set(retained_holds.values()),
        duplicate_slots=set(),
        occupied_matched_slots=set(),
        live_keys={res.identity_key for res in eligible},
        action_rows=[],
    )
    match_existing_managed_slots(state)
    _discard_expired_slot_matches(state)
    assign_unmatched_reservations(state)
    classify_desired_plan_slots(state)
    assemble_desired_actions(state)
    build_desired_diagnostics(state)
    return plan


def compute_desired_plan(
    reservations: list[Reservation] | DesiredPlanRequest,
    managed_slots: list[ManagedSlot] | None = None,
    max_events: int | None = None,
    plan_id: str | None = None,
    generated_at: datetime | None = None,
    **context: object,
) -> DesiredPlan:
    """Compute the deterministic desired slot plan for current reservations."""
    return _compute_desired_plan_from_request(
        build_desired_plan_request(
            reservations,
            managed_slots,
            max_events,
            plan_id,
            generated_at,
            **context,
        )
    )
