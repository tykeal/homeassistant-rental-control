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
from . import issuance
from . import reissue
from .associations import AssociationMode
from .associations import AssociationTuple
from .models import AdoptionRequest
from .models import AllocationOrigin
from .models import AllocationOwner
from .models import AllocationRecord
from .models import AllocationResult
from .registry import is_observed_alias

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

    _release_observed_alias(allocator, request)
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
    _LOGGER.info(
        "Adopted a shared allocation for slot %s",
        request.slot,
    )
    return AllocationResult(code=request.code, origin=origin)


def reserve_observed_code(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Reserve a suppressed slot's observed code under an alias identity.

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
    alias_key = issuance.observed_alias_key(request)
    _release_moved_observed_alias(allocator, request)
    if _slot_already_holds_code(allocator, request, alias_key):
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
        _LOGGER.info(
            "Reserved an observed code for excluded slot %s",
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
    alias_key = issuance.observed_alias_key(request)
    _release_moved_observed_alias(allocator, request)
    _release_historical_slot_aliases(allocator, request)
    if _slot_already_holds_code(allocator, request, alias_key):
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


def _slot_already_holds_code(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    alias_key: str,
) -> bool:
    """Return whether another owner stands for this slot on the observed code."""
    record = allocator._registry.records.get(request.code)
    return record is not None and any(
        owner.identity_key != alias_key
        and owner.entry_id == request.entry_id
        and owner.lockname == request.lockname
        and owner.slot == request.slot
        for owner in record.owners
    )


def _release_moved_observed_alias(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Remove this slot's observed alias when it points at another code."""
    alias_key = issuance.observed_alias_key(request)
    owned_code = allocator._registry.code_for_identity(alias_key)
    if owned_code is not None and owned_code != request.code:
        allocator._registry.release(alias_key)


def _release_historical_slot_aliases(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Remove earlier fingerprints' aliases for this physical slot.

    Only one identity can stand for a slot at a time, so an alias left
    by a prior fingerprint of the same booking is stale. Dropping it
    keeps the two from landing on one record, which would read as an
    adoption conflict and block the code from ever being reclaimed.
    """
    for historical_key in request.fingerprint_history:
        alias_key = issuance.observed_alias_key(request, identity_key=historical_key)
        if allocator._registry.code_for_identity(alias_key) is not None:
            allocator._registry.release(alias_key)


def _observed_alias_keys(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    identity_key: str,
) -> list[str]:
    """Return one identity's observed aliases on this entry's lock."""
    prefix = f"{identity_key}:observed:{request.entry_id}:{request.lockname}:"
    return [key for key in allocator._registry.by_identity if key.startswith(prefix)]


def _release_observed_alias(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
) -> None:
    """Remove the aliases this adoption makes redundant.

    An alias is a placeholder for a code the booking holds physically
    but does not own. Adoption records that ownership properly, so a
    placeholder for the same slot must give way even when it names the
    same code, and so must one that names the adopted code from another
    slot the code has since moved away from. Leaving either on the
    record would read as an adoption conflict and block the release of
    the code for good. Nothing is lost by releasing them, because the
    new owner is retained for as long as the lock reports its code
    anywhere in this entry's managed slots.

    Earlier fingerprints of the same booking leave placeholders too, and
    ``_coalesce_fingerprint_owner`` only clears them when the historical
    identity also held a real allocation. Sweep the whole history here so
    a suppressed slot that changes fingerprint before adoption resumes
    cannot leave a stale placeholder behind.
    """
    this_slot_suffix = f":{request.slot}"
    for identity_key in (request.identity_key, *request.fingerprint_history):
        for alias_key in _observed_alias_keys(allocator, request, identity_key):
            code = allocator._registry.code_for_identity(alias_key)
            if code == request.code:
                allocator._registry.release(alias_key)
            elif alias_key.endswith(this_slot_suffix):
                _retire_observed_alias(allocator, alias_key)


def _retire_observed_alias(allocator: DoorCodeAllocator, alias_key: str) -> None:
    """Release a superseded alias for this slot once it is recorded as unseen.

    An alias still recorded as seen on the lock is left for the sweep, which
    first records it as unseen (``defer_unseen_alias_release``) so that a
    later release is provable against the stored snapshot.
    """
    record = allocator._registry.record_for_identity(alias_key)
    if record is not None and any(
        owner.identity_key == alias_key and owner.lock_observed
        for owner in record.owners
    ):
        return
    allocator._registry.release(alias_key)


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
        _release_historical_observed_alias(allocator, request, historical_key)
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


def _release_historical_observed_alias(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    historical_key: str,
) -> None:
    """Remove a historical identity's observed alias for this physical slot."""
    alias_key = issuance.observed_alias_key(request, identity_key=historical_key)
    if allocator._registry.code_for_identity(alias_key) is not None:
        allocator._registry.release(alias_key)
