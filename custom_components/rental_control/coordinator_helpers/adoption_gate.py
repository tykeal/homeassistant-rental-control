# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Evaluation and reporting for the allocator's adoption gate.

The adoption gate decides whether an entry may issue door codes at all. A
shut gate withholds every code for the entry, so the reason it is shut has
to be visible in the log rather than inferred from missing codes.

Only a slot that cannot be read shuts the gate: it may hold a code the
integration cannot see. A readable slot holding a code that matches no
current reservation is out of spec and the plan clears it; until it is
cleared the allocator keeps that code reserved (see
``recovery.unrecorded_lock_codes``), so it never withholds other codes.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..allocator.models import CycleObservation

_LOGGER = logging.getLogger(__name__)

_UNREADABLE_REASON = (
    "unreadable, so it may still hold a code this integration cannot see"
)

# Entries whose shut gate has already been reported, mapped to the blocking
# slots that were reported. Reporting only repeats when they change, because
# the gate is re-evaluated on every refresh.
_reported: dict[str, tuple[int, ...]] = {}


@dataclass(frozen=True)
class AdoptionGateStatus:
    """The adoption gate outcome and the slots that are holding it shut."""

    complete: bool
    unreadable_slots: frozenset[int] = field(default_factory=frozenset)

    @property
    def signature(self) -> tuple[int, ...]:
        """Return a comparable summary of why the gate is shut."""
        return tuple(sorted(self.unreadable_slots))


def evaluate(
    observation: CycleObservation,
    *,
    excluded: frozenset[int] = frozenset(),
) -> AdoptionGateStatus:
    """Return whether every managed slot that is not excluded was read."""
    unreadable = frozenset(observation.unreadable_slots) - excluded
    return AdoptionGateStatus(complete=not unreadable, unreadable_slots=unreadable)


def report(
    entry_id: str,
    lockname: str | None,
    status: AdoptionGateStatus,
) -> None:
    """Log why an entry withholds issuance, once per distinct condition."""
    if status.complete:
        if _reported.pop(entry_id, None) is not None:
            _LOGGER.info(
                "Rental Control entry %s accounted for every managed slot on "
                "lock %s, so its adoption gate reopened. Door code issuance "
                "resumes on the next refresh, unless another entry is still "
                "waiting for its first adoption cycle",
                entry_id,
                lockname or "unknown lock",
            )
        return
    if _reported.get(entry_id) == status.signature:
        return
    _reported[entry_id] = status.signature
    _LOGGER.warning(
        "Rental Control entry %s is withholding ALL door code issuance on "
        "lock %s: %s. No door codes will be created or updated for this "
        "entry until every listed slot is resolved. %s",
        entry_id,
        lockname or "unknown lock",
        _blocking_detail(status),
        _remediation(),
    )


def forget_entry(entry_id: str) -> None:
    """Drop the reporting state for an entry that is going away."""
    _reported.pop(entry_id, None)


def reset_reporting() -> None:
    """Drop all reporting state, so the next shut gate reports again."""
    _reported.clear()


def _blocking_detail(status: AdoptionGateStatus) -> str:
    """Return the per-slot description of what is holding the gate shut."""
    return "; ".join(
        f"slot {slot} is {_UNREADABLE_REASON}"
        for slot in sorted(status.unreadable_slots)
    )


def _remediation() -> str:
    """Return the operator-facing recovery advice for a shut gate."""
    return (
        "Restore readable Keymaster entities for the unreadable slots, "
        "reconfigure this entry's start slot or event count so the "
        "managed range no longer covers them, or call the "
        "rental_control.set_slot_exclusion action to exclude each dead "
        "slot."
    )


__all__ = [
    "AdoptionGateStatus",
    "evaluate",
    "forget_entry",
    "report",
    "reset_reporting",
]
