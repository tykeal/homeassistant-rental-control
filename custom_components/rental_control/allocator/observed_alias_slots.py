# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Maintain the observed-code aliases that reserve a slot's physical code.

An alias of a slot that names another code, or one left by an earlier
fingerprint of the booking, is never released during adoption. It keeps
reserving its code and is released only by the guarded sweep, which
first records it as unseen (``shared_slot_deferrals``) so that the release
is provable against the stored snapshot, and which keeps it while no such
proof exists. Several owners of one slot are not an adoption conflict.
"""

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
    """Return the slot's alias key for the observed code.

    An alias of this slot on another code keeps reserving that code until
    the sweep retires it, so a successor key takes the observed one and
    every code the slot presented stays reserved.
    """
    held = slot_alias_keys(allocator, request)
    for key in held:
        if allocator._registry.code_for_identity(key) == request.code:
            return key
    base = issuance.observed_alias_key(request)
    candidates = (base, *(f"{base}-{n}" for n in range(1, 1 + len(held))))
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
    """Remove an alias that names the adopted code from a slot it left.

    An alias is a placeholder for a code the booking holds physically but
    does not own. Adoption records that ownership properly, so a
    placeholder naming the adopted code from another slot the code has
    since moved away from would read as an adoption conflict and block
    the release of the code for good; nothing is lost by releasing it,
    because the new owner is retained for as long as the lock reports its
    code anywhere in this entry's managed slots. Placeholders of this same
    slot, including those of earlier fingerprints, are left for the
    sweep as described in the module docstring.
    """
    for identity_key in (request.identity_key, *request.fingerprint_history):
        this_slot = slot_alias_keys(allocator, request, identity_key)
        for alias_key in _observed_alias_keys(allocator, request, identity_key):
            code = allocator._registry.code_for_identity(alias_key)
            if code == request.code and alias_key not in this_slot:
                allocator._registry.release(alias_key)
