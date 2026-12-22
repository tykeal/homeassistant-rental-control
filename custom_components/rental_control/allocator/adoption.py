# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Adoption helpers for the shared door-code allocator."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
import logging
from typing import TYPE_CHECKING

from . import adoption_reports
from . import observed_alias_slots
from . import reissue
from .associations import AssociationMode
from .associations import AssociationTuple
from .models import AdoptionRequest
from .models import AllocationOrigin
from .models import AllocationOwner
from .models import AllocationRecord
from .models import AllocationResult
from .registry import is_observed_alias
from .registry_mutation import log_after_commit

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)


def associated_alias_candidates(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    associations: Mapping[str, AssociationTuple],
) -> tuple[str, ...]:
    """Find observed aliases at this verified shared physical slot.

    This is a read-only migration plan. Callers must still durably commit the
    complete protected snapshot and revalidate the allocator generation before
    removing any candidate alias.
    """
    target = associations.get(request.entry_id)
    if (
        target is None
        or target.mode is not AssociationMode.VERIFIED
        or target.verified_keymaster_entry_id is None
        or request.slot is None
        or not request.code.isdecimal()
    ):
        return ()
    record = allocator._registry.records.get(request.code)
    if record is None:
        return ()

    candidates: list[str] = []
    for owner in record.owners:
        if (
            owner.entry_id == request.entry_id
            or not is_observed_alias(owner.identity_key)
            or not owner.lock_observed
            or owner.slot != request.slot
        ):
            continue
        association = associations.get(owner.entry_id)
        if (
            association is not None
            and association.mode is AssociationMode.VERIFIED
            and association.verified_keymaster_entry_id
            == target.verified_keymaster_entry_id
        ):
            candidates.append(owner.identity_key)
    return tuple(sorted(candidates))


def adopt_associated_alias_unlocked(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    associations: Mapping[str, AssociationTuple],
) -> AllocationResult:
    """Replace same-lock observed aliases with one real staged owner.

    This helper is for an isolated registry candidate: callers must durably
    acknowledge the complete protected snapshot before publishing it. It
    never moves a known owner between Keymaster entries.
    """
    _coalesce_fingerprint_owner(allocator, request)
    existing = allocator._registry.record_for_identity(request.identity_key)
    if (
        existing is not None and existing.code != request.code
    ) or reissue.forced_hold_matches_slot(
        allocator, request.entry_id, request.lockname, request.slot
    ):
        return adopt_unlocked(allocator, request)

    aliases = associated_alias_candidates(allocator, request, associations)
    if aliases and not allocator._registry.release_observed_aliases(
        aliases,
        request.code,
        request.slot or 0,
    ):
        return AllocationResult(reason="association_alias_changed")
    return adopt_unlocked(allocator, request)


def adopt_unlocked(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> AllocationResult:
    """Adopt an observed code while the allocator lock is already held."""
    now = datetime.now(UTC).isoformat()
    _coalesce_fingerprint_owner(allocator, request)
    existing = allocator._registry.record_for_identity(request.identity_key)
    if existing is not None and existing.code != request.code:
        if reissue.forced_hold_matches_slot(
            allocator, request.entry_id, request.lockname, request.slot
        ):
            _LOGGER.info(
                "Skipped an observed code during a forced re-issue hold for slot %d",
                request.slot,
            )
            owner = next(
                owner
                for owner in existing.owners
                if owner.identity_key == request.identity_key
            )
            return AllocationResult(
                code=existing.code,
                origin=owner.origin,
                reason="reissue_pending",
            )
        observed_ref = allocator.code_ref(request.code)
        _record_mismatched_observed_owner(allocator, request, observed_ref, now)
        adoption_reports.report_identity_mismatch(
            allocator, request, existing, observed_ref
        )
        return AllocationResult(
            code=request.code,
            origin=AllocationOrigin.ADOPTED,
            reason="identity_code_mismatch",
        )

    observed_alias_slots.release_observed_alias(allocator, request)
    adoption_reports.clear_identity_mismatches(
        allocator,
        request.entry_id,
        {request.identity_key, *request.fingerprint_history},
    )
    origin = (
        next(
            owner.origin
            for owner in existing.owners
            if owner.identity_key == request.identity_key
        )
        if existing is not None
        else AllocationOrigin.ADOPTED
    )
    owner = AllocationOwner(
        entry_id=request.entry_id,
        identity_key=request.identity_key,
        origin=origin,
        lockname=request.lockname,
        slot=request.slot,
        lock_observed=True,
        first_seen=now,
        last_seen=now,
    )
    before = allocator._registry.records.get(request.code)
    before_identities = (
        {owner.identity_key for owner in before.owners} if before is not None else set()
    )
    record = allocator._registry.add_owner(
        request.code,
        request.code_length,
        owner,
        allocator.code_ref(request.code),
        now,
    )
    if (
        before is not None
        and request.identity_key not in before_identities
        and len(record.owners) > 1
    ):
        adoption_reports.report_adoption_conflict(allocator, record)
    log_after_commit(
        allocator, _LOGGER, "Adopted a shared allocation for slot %s", request.slot
    )
    return AllocationResult(code=request.code, origin=origin)


def defer_adoption_move(
    allocator: DoorCodeAllocator, request: AdoptionRequest, reason: str | None
) -> AllocationResult | None:
    """Keep an unresolved same-code binding and reserve the destination read."""
    if reason != "unverifiable_original_keymaster":
        return None
    record = allocator._registry.records.get(request.code)
    if record is None or not any(
        (owner.entry_id, owner.lockname, owner.identity_key)
        == (request.entry_id, request.lockname, request.identity_key)
        and not owner.lock_observed
        and owner.slot not in (None, request.slot)
        for owner in record.owners
    ):
        return None
    reserve_observed_code(allocator, request)
    return AllocationResult(reason=reason)


def reserve_observed_code(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Reserve a slot's observed code without assigning it to the booking.

    The code is recorded at its own length so that it is unavailable to
    every entry sharing the lock, without assigning it to any
    reservation. The alias is recorded even when another booking already
    owns the code: that owner may be released once its own slot clears,
    and the code must stay reserved for as long as this slot still
    presents it. An alias is not an issuance owner, so sharing a record
    with one neither raises a conflict nor holds the owner back.

    Nothing is added when an owner already stands for this same physical
    slot, because that owner is retained while the slot presents the
    code anyway.
    """
    if not request.code.isdecimal():
        return
    alias_key = observed_alias_slots.claim_slot_alias_key(allocator, request)
    if observed_alias_slots.slot_already_holds_code(allocator, request, alias_key):
        return
    record = allocator._registry.records.get(request.code)
    joining = record is None or not any(
        owner.identity_key == alias_key for owner in record.owners
    )
    now = datetime.now(UTC).isoformat()
    owner = AllocationOwner(
        entry_id=request.entry_id,
        identity_key=alias_key,
        origin=AllocationOrigin.ADOPTED,
        lockname=request.lockname,
        slot=request.slot,
        lock_observed=True,
        first_seen=now,
        last_seen=now,
    )
    allocator._registry.add_owner(
        request.code,
        request.code_length,
        owner,
        allocator.code_ref(request.code),
        now,
    )
    if joining:
        log_after_commit(
            allocator,
            _LOGGER,
            "Reserved an observed code for slot %s",
            request.slot,
        )


def _record_mismatched_observed_owner(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    observed_ref: str,
    now: str,
) -> None:
    """Record observed-code ownership without moving the primary identity.

    As in ``reserve_observed_code``, nothing is added when another owner
    already stands for this same physical slot on the observed code: that
    owner keeps the code reserved, and a second same-slot owner could
    never hold the slot's single allocation fence.
    """
    alias_key = observed_alias_slots.claim_slot_alias_key(allocator, request)
    if observed_alias_slots.slot_already_holds_code(allocator, request, alias_key):
        return
    owner = AllocationOwner(
        entry_id=request.entry_id,
        identity_key=alias_key,
        origin=AllocationOrigin.ADOPTED,
        lockname=request.lockname,
        slot=request.slot,
        lock_observed=True,
        first_seen=now,
        last_seen=now,
    )
    before = allocator._registry.records.get(request.code)
    before_identities = (
        {owner.identity_key for owner in before.owners} if before is not None else set()
    )
    record = allocator._registry.add_owner(
        request.code, request.code_length, owner, observed_ref, now
    )
    if before is not None and alias_key not in before_identities:
        if len(record.owners) > 1:
            adoption_reports.report_adoption_conflict(allocator, record)


def _coalesce_fingerprint_owner(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Re-key a historical owner before adoption conflict detection."""
    if not request.fingerprint_history:
        return
    if request.identity_key in allocator._registry.by_identity:
        return
    for historical_key in request.fingerprint_history:
        code = allocator._registry.by_identity.get(historical_key)
        if code is None:
            continue
        record = allocator._registry.records.get(code)
        if record is None:
            allocator._registry.by_identity.pop(historical_key, None)
            continue
        _rekey_historical_owner(
            allocator, record, historical_key, request.identity_key, request.code
        )
        return


def _rekey_historical_owner(
    allocator: DoorCodeAllocator,
    record: AllocationRecord,
    historical_key: str,
    identity_key: str,
    new_code: str,
) -> None:
    """Move or remove one historical owner while preserving other owners."""
    for owner in list(record.owners):
        if owner.identity_key != historical_key:
            continue
        allocator._registry.by_identity.pop(historical_key, None)
        if record.code == new_code:
            owner.identity_key = identity_key
            allocator._registry.by_identity[identity_key] = record.code
            return
        record.owners.remove(owner)
        if not record.owners:
            allocator._registry.records.pop(record.code, None)
        return
