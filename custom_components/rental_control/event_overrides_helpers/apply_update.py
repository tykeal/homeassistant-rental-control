# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
"""Pure update-times and overwrite helpers for EventOverrides."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.util import dt as dt_util


def build_update_time_suppression(lockname: str, slot: int, res: Any) -> dict[str, str]:
    """Return the state-suppression payload for update-times."""
    return {
        f"datetime.{lockname}_code_slot_{slot}_date_range_start": res.buffered_start.isoformat(),
        f"datetime.{lockname}_code_slot_{slot}_date_range_end": res.buffered_end.isoformat(),
    }


def parse_drift_fields(reason: str | None) -> list[str]:
    """Return parsed drift field names from an overwrite reason string."""
    if not reason or not reason.startswith("drifted fields: "):
        return []
    return [
        field.strip()
        for field in reason[len("drifted fields: ") :].split(",")
        if field.strip()
    ]


def build_replacement_plan_id(slot: int, uuid4: Callable[[], object]) -> str:
    """Return the synthetic plan id used for clear-before-replace set calls."""
    return f"replace-{slot}-{uuid4()}"


def realign_update_times_override(
    overrides: Any, coordinator: Any, slot: int, res: Any
) -> bool:
    """Re-seed a missing or stale override from a fresh exact lock match.

    UPDATE_TIMES is planned only when the lock already shows the reservation's
    exact display name and code.  In-memory overrides are not restored after a
    restart and can retain a superseded name, which would make the ownership
    check fail on every refresh.  When a fresh read still shows this exact
    reservation, record it so the date update can proceed; otherwise keep the
    existing override and let the ownership check stop the write.
    """
    if overrides.verify_slot_ownership(slot, res.slot_name):
        return False
    if slot in overrides._pending_fences:
        return False
    display_name = getattr(res, "display_slot_name", None)
    reader = getattr(coordinator, "_read_slot_snapshot", None)
    if not display_name or not res.slot_code or not callable(reader):
        return False
    snapshot = reader(slot)
    if snapshot.name_state != display_name or snapshot.pin_state != res.slot_code:
        return False
    start = dt_util.parse_datetime(snapshot.start_state or "")
    end = dt_util.parse_datetime(snapshot.end_state or "")
    if start is None or end is None:
        return False
    overrides._overrides[slot] = overrides._override_dict(
        res.slot_code, res.slot_name, start, end
    )
    overrides._slot_miss_counts.pop(slot, None)
    overrides._advance_feedback_generation(slot)
    return True
