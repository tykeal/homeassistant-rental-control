# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Maintain the observed-code aliases that reserve a slot's physical code."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import issuance
from .models import AdoptionRequest
from .registry import is_slot_alias_suffix

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator


def slot_alias_keys(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    identity_key: str | None = None,
) -> list[str]:
    """Return every alias key one identity holds for this physical slot."""
    base = issuance.observed_alias_key(request, identity_key=identity_key)
    prefix = base.rpartition(":")[0]
    return [
        key
        for key in allocator._registry.by_identity
        if key.rpartition(":")[0] == prefix
        and is_slot_alias_suffix(key.rpartition(":")[2], request.slot)
    ]


def claim_slot_alias_key(allocator: DoorCodeAllocator, request: AdoptionRequest) -> str:
    """Return the slot's alias key for the observed code, retiring older claims.

    An alias of this slot on another code is released once it is recorded
    as unseen; until then it keeps reserving that code and a successor key
    takes the observed one, so every code the slot presented stays
    reserved.
    """
    for key in slot_alias_keys(allocator, request):
        code = allocator._registry.code_for_identity(key)
        if code == request.code:
            return key
        retire_observed_alias(allocator, key)
    base = issuance.observed_alias_key(request)
    candidates = (
        base,
        *(
            f"{base}-{n}"
            for n in range(1, 1 + len(slot_alias_keys(allocator, request)))
        ),
    )
    return next(
        key for key in candidates if allocator._registry.code_for_identity(key) is None
    )


def slot_already_holds_code(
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


def release_historical_slot_aliases(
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
        release_historical_observed_alias(allocator, request, historical_key)


def release_historical_observed_alias(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    historical_key: str,
) -> None:
    """Remove a historical identity's observed aliases for this physical slot."""
    for alias_key in slot_alias_keys(allocator, request, historical_key):
        allocator._registry.release(alias_key)


def _observed_alias_keys(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    identity_key: str,
) -> list[str]:
    """Return one identity's observed aliases on this entry's lock."""
    prefix = f"{identity_key}:observed:{request.entry_id}:{request.lockname}:"
    return [key for key in allocator._registry.by_identity if key.startswith(prefix)]


def release_observed_alias(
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
    for identity_key in (request.identity_key, *request.fingerprint_history):
        this_slot = slot_alias_keys(allocator, request, identity_key)
        for alias_key in _observed_alias_keys(allocator, request, identity_key):
            code = allocator._registry.code_for_identity(alias_key)
            if code == request.code:
                allocator._registry.release(alias_key)
            elif alias_key in this_slot:
                retire_observed_alias(allocator, alias_key)


def retire_observed_alias(allocator: DoorCodeAllocator, alias_key: str) -> None:
    """Release a superseded alias for this slot once it is recorded as unseen.

    An alias still recorded as seen on the lock is left for the sweep, which
    first records it as unseen (``shared_slot_deferrals``) so that a
    later release is provable against the stored snapshot.
    """
    record = allocator._registry.record_for_identity(alias_key)
    if record is not None and any(
        owner.identity_key == alias_key and owner.lock_observed
        for owner in record.owners
    ):
        return
    allocator._registry.release(alias_key)
