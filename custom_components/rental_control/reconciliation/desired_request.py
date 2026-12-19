# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Desired-plan request model and legacy argument validation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .plan_models import ManagedSlot
from .plan_models import Reservation

_ALLOWED_CONTEXT = {"entry_id", "lockname", "start_slot"}


@dataclass(slots=True)
class DesiredPlanRequest:
    """Bundled inputs for desired-plan computation."""

    reservations: list[Reservation]
    managed_slots: list[ManagedSlot]
    max_events: int
    plan_id: str
    generated_at: datetime
    entry_id: str | None = None
    lockname: str | None = None
    start_slot: int | None = None


def build_desired_plan_request(
    reservations: list[Reservation] | DesiredPlanRequest,
    managed_slots: list[ManagedSlot] | None = None,
    max_events: int | None = None,
    plan_id: str | None = None,
    generated_at: datetime | None = None,
    **context: object,
) -> DesiredPlanRequest:
    """Validate legacy arguments and return a desired-plan request."""
    unknown = set(context) - _ALLOWED_CONTEXT
    if unknown:
        raise TypeError(
            f"Unknown compute_desired_plan context keys: {sorted(unknown)!r}"
        )
    if isinstance(reservations, DesiredPlanRequest):
        if (
            any(
                value is not None
                for value in (managed_slots, max_events, plan_id, generated_at)
            )
            or context
        ):
            raise TypeError("DesiredPlanRequest cannot be combined with legacy args")
        return reservations
    if (
        managed_slots is None
        or max_events is None
        or plan_id is None
        or generated_at is None
    ):
        raise TypeError(
            "compute_desired_plan requires managed_slots, max_events, plan_id, and generated_at"
        )
    entry_id = context.get("entry_id")
    lockname = context.get("lockname")
    start_slot = context.get("start_slot")
    if entry_id is not None and not isinstance(entry_id, str):
        raise TypeError("entry_id must be a string or None")
    if lockname is not None and not isinstance(lockname, str):
        raise TypeError("lockname must be a string or None")
    if start_slot is not None and not isinstance(start_slot, int):
        raise TypeError("start_slot must be an integer or None")
    return DesiredPlanRequest(
        reservations=reservations,
        managed_slots=managed_slots,
        max_events=max_events,
        plan_id=plan_id,
        generated_at=generated_at,
        entry_id=entry_id,
        lockname=lockname,
        start_slot=start_slot,
    )
