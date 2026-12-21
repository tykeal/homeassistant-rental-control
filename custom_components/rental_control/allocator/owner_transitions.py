# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Judge staged owner removals against the shared release guard."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from . import reissue
from .allocator_protocol import AllocatorState
from .models import AllocationOwner
from .models import CycleObservation
from .models import ForcedReleaseExemption
from .registry import AllocationRegistry
from .unfenced_relocation import unfenced_move_authorized


@dataclass(frozen=True, slots=True)
class OwnerRefusal:
    """Why one staged owner removal was refused, without exposing a code."""

    identity_key: str
    reason: str
    code_ref: str | None
    slot: int | None

    def describe(self) -> str:
        """Return a log- and diagnostics-safe description of the refusal."""
        ref = (self.code_ref or "unknown")[:8]
        return f"{self.reason} (record {ref}, slot {self.slot})"


def owner_transition_refusals(
    allocator: AllocatorState,
    observations: list[CycleObservation],
    before: AllocationRegistry,
    after: AllocationRegistry,
    *,
    rekeys: tuple[tuple[str, str], ...] = (),
    forced_release_identities: frozenset[str] = frozenset(),
    unfenced_moves: frozenset[str] = frozenset(),
) -> dict[str, OwnerRefusal]:
    """Return every staged owner removal the release guard refuses."""
    rekey_map = dict(rekeys)
    old_owners = _owners_by_identity(before)
    new_owners = _owners_by_identity(after)
    removed: list[tuple[str, str, AllocationOwner]] = []
    for identity_key, (code, owner) in old_owners.items():
        new = new_owners.get(identity_key)
        if new is not None and _same_owner_location(code, owner, *new):
            continue
        rekey = rekey_map.get(identity_key)
        if (
            rekey is not None
            and (replacement := new_owners.get(rekey)) is not None
            and _same_owner_location(code, owner, *replacement)
        ):
            continue
        if any(
            reissue.is_forced_release_hold(new_key)
            and _same_owner_location(code, owner, new_code, new_owner)
            for new_key, (new_code, new_owner) in new_owners.items()
        ):
            continue
        removed.append((code, identity_key, owner))

    releasing = frozenset(identity_key for _, identity_key, _ in removed)
    refusals: dict[str, OwnerRefusal] = {}
    for code, identity_key, owner in removed:
        record = before.records.get(code)
        if record is None:
            refusals[identity_key] = OwnerRefusal(
                identity_key, "record_missing", None, owner.slot
            )
            continue
        if identity_key in unfenced_moves and unfenced_move_authorized(
            allocator.hass,
            (record, owner, new_owners.get(identity_key)),
            observations,
            releasing,
        ):
            continue
        exemption = (
            ForcedReleaseExemption(code, owner.entry_id, identity_key)
            if (
                reissue.is_forced_release_hold(identity_key)
                or identity_key in forced_release_identities
            )
            else None
        )
        reason = allocator._release_guard_reason(
            record,
            [owner],
            observations,
            forced_release=exemption,
            releasing=releasing,
        )
        if reason is not None:
            refusals[identity_key] = OwnerRefusal(
                identity_key, reason, record.code_ref, owner.slot
            )
    return refusals


def owner_transition_authorizer(
    allocator: AllocatorState,
    observations: list[CycleObservation],
    *,
    rekeys: tuple[tuple[str, str], ...] = (),
    forced_release_identities: frozenset[str] = frozenset(),
    unfenced_moves: frozenset[str] = frozenset(),
) -> Callable[[AllocationRegistry, AllocationRegistry], bool]:
    """Re-run the release guard for every protected owner transition.

    ``unfenced_moves`` names owners that may also move within their lock
    on the proof in ``unfenced_relocation`` when they hold no fence.
    """

    def authorize(before: AllocationRegistry, after: AllocationRegistry) -> bool:
        """Approve only staged owner removals that pass release guards."""
        return not owner_transition_refusals(
            allocator,
            observations,
            before,
            after,
            rekeys=rekeys,
            forced_release_identities=forced_release_identities,
            unfenced_moves=unfenced_moves,
        )

    return authorize


def _owners_by_identity(
    registry: AllocationRegistry,
) -> dict[str, tuple[str, AllocationOwner]]:
    """Index persisted owners by their globally unique reservation identity."""
    return {
        owner.identity_key: (record.code, owner)
        for record in registry.records.values()
        for owner in record.owners
    }


def _same_owner_location(
    first_code: str,
    first: AllocationOwner,
    second_code: str,
    second: AllocationOwner,
) -> bool:
    """Compare code and physical location while ignoring observation timestamps."""
    return (
        first_code == second_code
        and first.entry_id == second.entry_id
        and first.lockname == second.lockname
        and first.slot == second.slot
    )
