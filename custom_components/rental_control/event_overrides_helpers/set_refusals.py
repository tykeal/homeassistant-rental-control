# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Report planned lock writes and clears the verified path refused, once each.

An allocated (or reused) door code is only bookkeeping: it reaches the
lock solely through a confirmed write. These warnings say plainly that
nothing was written, so a code shown as allocated is never mistaken for
one programmed on the lock, and that a slot planned to be cleared still
holds its code.
"""

from __future__ import annotations

from typing import Any

_REASONS = {
    "adoption_pending": "the lock has not been fully adopted yet",
    "capability_unavailable": "the slot's Keymaster entities are not ready",
    "clear_evidence_failed": "the slot's lock evidence could not be evaluated",
    "clear_unowned": "no door code record of an ended reservation is bound to the slot",
    "code_owner_current": "the slot's code belongs to a current reservation "
    "(an operator override is kept for its stay)",
    "code_owner_other_entry": "the slot's code is recorded for another entry",
    "slot_owner_other_entry": "another entry's door code record stands for the slot",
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
    "owner_unbound": "the code record has no lock slot (an operator-kept code "
    "may stand for the reservation)",
    "owner_other_slot": "the code record stands for a different slot",
    "owner_unfenced": "the code record's slot was never authorized for a write",
    "rebind_hold": "a lock rebind hold retains earlier work",
    "registry_unavailable": "the protected code registry is not ready",
    "relocation_commit_refused": "moving the code record was not committed",
    "relocation_evidence_failed": "the lock evidence could not be evaluated",
    "safety_history_invalid": "the protected safety history is invalid",
    "source_pending_clear": "the record's previous slot still awaits a clear",
    "source_held": "a hold still depends on the record's previous slot",
    "source_unreadable": "the record's previous slot could not be read",
    "slot_owner_current": "a current reservation's door code record is bound "
    "to the slot",
    "slot_unreadable": "the slot could not be read",
    "slots_unreadable": "a managed slot could not be read to rule out the code",
    "target_claimed": "another code record already claims the slot",
    "target_fenced": "another protected operation is pending for the slot",
    "target_not_free": "the slot is not confirmed empty",
    "target_unmanaged": "the slot is not a readable managed slot",
}


_SUBJECTS = {
    "clear": "the clear of slot %d",
    "set": "its allocated door code into slot %d",
    "update_times": "the access dates of slot %d",
}


def report_set_refusal(
    overrides: Any,
    coordinator: Any,
    slot: int,
    reason: str | None,
    kind: str = "set",
) -> None:
    """Warn once per slot, write kind and reason; forget it once authorized."""
    refusals: dict[tuple[int, str], str] = overrides._set_refusals
    key = (slot, kind)
    if reason is None:
        if refusals.pop(key, None) is not None:
            overrides._logger.info(
                "Rental Control entry %s is authorized to write slot %d (%s) "
                "again; the lock has not confirmed the write yet",
                _entry_id(coordinator),
                slot,
                kind,
            )
        return
    if refusals.get(key) == reason:
        return
    refusals[key] = reason
    overrides._logger.warning(
        "Rental Control entry %s did not write "
        + _SUBJECTS.get(kind, "slot %d")
        + " on the lock: %s (%s). Nothing was written; it will retry on "
        "later refreshes",
        _entry_id(coordinator),
        slot,
        _REASONS.get(reason, "the write was not authorized"),
        reason,
    )


def report_intent_refusal(
    overrides: Any,
    coordinator: Any,
    slot: int,
    identity_key: str,
    kind: str = "set",
    reason: str | None = None,
) -> None:
    """Warn that no intent was prepared, naming the ledger cause if unknown."""
    reason = reason or ledger_refusal_reason(coordinator, slot, identity_key)
    report_set_refusal(overrides, coordinator, slot, reason, kind)


def ledger_refusal_reason(coordinator: Any, slot: int, identity_key: str) -> str:
    """Name why the owner's ledger location cannot authorize the slot."""
    from ..allocator.singleton import get_allocator

    allocator = get_allocator(coordinator.hass)
    registry = getattr(allocator, "_registry", None)
    record = registry.record_for_identity(identity_key) if registry else None
    owners = [
        owner
        for owner in getattr(record, "owners", ())
        if owner.identity_key == identity_key
    ]
    if len(owners) != 1:
        return "owner_missing"
    if owners[0].slot is None:
        return "owner_unbound"
    if owners[0].slot != slot:
        return "owner_other_slot"
    return "intent_unavailable"


def _entry_id(coordinator: Any) -> str:
    """Return the coordinator's config entry ID for log context."""
    entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    return entry_id if isinstance(entry_id, str) else "unknown"
