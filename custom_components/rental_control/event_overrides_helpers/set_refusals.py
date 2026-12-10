# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Report planned door code writes the verified path refused, once each."""

from __future__ import annotations

from typing import Any

_REASONS = {
    "adoption_pending": "the lock has not been fully adopted yet",
    "capability_unavailable": "the slot's Keymaster entities are not ready",
    "code_observed": "the reservation's code is already present on the lock",
    "entry_not_verified": "the entry is not linked to a verified lock",
    "intent_unavailable": "the protected write authorization is unavailable",
    "observation_not_current": "the lock could not be freshly verified",
    "owner_invalid": "the code record's slot location is inconsistent",
    "owner_missing": "the reservation has no door code record",
    "owner_observed": "the code record is bound to a slot it was seen in",
    "owner_other_lock": "the code record belongs to a different lock",
    "owner_held": "a re-issue hold still retains the reservation's code",
    "owner_shared": "the code record is shared or held",
    "owner_unfenced": "the code record's slot was never authorized for a write",
    "rebind_hold": "a lock rebind hold retains earlier work",
    "registry_unavailable": "the protected code registry is not ready",
    "relocation_commit_refused": "moving the code record was not committed",
    "relocation_evidence_failed": "the lock evidence could not be evaluated",
    "safety_history_invalid": "the protected safety history is invalid",
    "source_pending_clear": "the record's previous slot still awaits a clear",
    "source_held": "a hold still depends on the record's previous slot",
    "source_unreadable": "the record's previous slot could not be read",
    "target_claimed": "another code record already claims the slot",
    "target_fenced": "another protected operation is pending for the slot",
    "target_not_free": "the slot is not confirmed empty",
    "target_unmanaged": "the slot is not a readable managed slot",
}


def report_set_refusal(
    overrides: Any, coordinator: Any, slot: int, reason: str | None
) -> None:
    """Warn once per slot and reason; forget the slot once a write proceeds."""
    refusals: dict[int, str] = overrides._set_refusals
    if reason is None:
        if refusals.pop(slot, None) is not None:
            overrides._logger.info(
                "Rental Control entry %s may program slot %d again",
                _entry_id(coordinator),
                slot,
            )
        return
    if refusals.get(slot) == reason:
        return
    refusals[slot] = reason
    overrides._logger.warning(
        "Rental Control entry %s did not program its planned door code into "
        "slot %d: %s (%s). It will retry on later refreshes",
        _entry_id(coordinator),
        slot,
        _REASONS.get(reason, "the write was not authorized"),
        reason,
    )


def _entry_id(coordinator: Any) -> str:
    """Return the coordinator's config entry ID for log context."""
    entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    return entry_id if isinstance(entry_id, str) else "unknown"
