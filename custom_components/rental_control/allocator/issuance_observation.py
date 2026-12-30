# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Observation validation and slot accounting for allocator refresh cycles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import adoption_notices
from . import lock_holds
from . import recovery
from .adoption_barriers import barrier_allows_adoption
from .models import AdoptionRequest
from .models import AllocationRequest
from .models import CycleObservation
from .models import CycleRequest
from .models import ObservedLock

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator


def request_matches_observation(request: CycleRequest) -> bool:
    """Prevent a cycle from authorizing owners of a different observed lock."""
    items: list[AdoptionRequest | AllocationRequest] = [
        *request.adoptions,
        *request.observed_reservations,
        *request.allocations,
    ]
    return all(
        item.entry_id == request.observation.entry_id
        and item.lockname == request.observation.lockname
        for item in items
    ) and all(
        directive.entry_id == request.observation.entry_id
        and directive.lockname == request.observation.lockname
        for directive in request.forced_reissues
    )


def account_for_observation(
    allocator: DoorCodeAllocator, request: CycleRequest
) -> frozenset[int]:
    """Record what this cycle read of the lock; return unaccounted slots."""
    observation = request.observation
    unaccounted = unaccounted_slots(
        allocator, observation, excluded=request.excluded_slots
    )
    track_pending_adoption_slots(
        allocator,
        observation.entry_id,
        blocking_slots(allocator, observation, request.excluded_slots),
    )
    record_adoption(allocator, request, unaccounted=unaccounted)
    return unaccounted


def record_adoption(
    allocator: DoorCodeAllocator,
    request: CycleRequest,
    *,
    unaccounted: frozenset[int],
) -> None:
    """Update what the allocator has observed of this entry's lock.

    A complete cycle with nothing unaccounted records the lock and its
    managed slots. An incomplete cycle withdraws that record because it may
    leave a code in the lock that the registry has not observed.
    """
    observation = request.observation
    entry_id = observation.entry_id
    lockname = observation.lockname
    sound = request.adoption_complete and not unaccounted
    if not barrier_allows_adoption(allocator, entry_id, lockname):
        # Only a read of the barrier's own lock shows the codes it guards.
        sound = False
    if lockname is not None and not sound:
        allocator._adopted_locks.pop(entry_id, None)
        if allocator._registry_lost:
            recovery.reopen_adoption(allocator, entry_id)
    if sound:
        if lockname is not None:
            observed = ObservedLock(lockname, observation.managed_slots)
            allocator._adopted_locks[entry_id] = observed
            lock_holds.record_observed_lock(allocator, entry_id, observed)
        allocator._pending_adoption.discard(entry_id)
        allocator._readoption_barriers.pop(entry_id, None)
        if not allocator._pending_adoption:
            allocator._gate_deadline = 0.0
            allocator._gate_warning_sent = False
        adoption_notices.reconcile(allocator)
    track_read_lock(allocator, request)


def track_read_lock(allocator: DoorCodeAllocator, request: CycleRequest) -> None:
    """Remember the codes the entry's latest read shows on each slot.

    A slot that reads unreadable keeps the code it last showed on the same
    lock. Every remembered code stays reserved (see
    ``recovery.unrecorded_lock_codes``) until a read shows its slot without
    it, so a stale code awaiting its clear is never issued to anyone else.
    The slots whose code is unknown are kept to tell whether the read
    covered the lock in full.
    """
    observation = request.observation
    entry_id = observation.entry_id
    lockname = observation.lockname
    if lockname is None:
        allocator._read_locks.pop(entry_id, None)
        return
    known = known_slots(allocator, observation)
    codes = {**_carried_codes(allocator, observation), **observation.slot_codes}
    allocator._read_locks[entry_id] = (
        ObservedLock(lockname, observation.managed_slots),
        codes,
        frozenset(observation.unreadable_slots - known),
    )


def _carried_codes(
    allocator: DoorCodeAllocator, observation: CycleObservation
) -> dict[int, str]:
    """Return the codes last read on the same lock from now-unreadable slots."""
    prior = getattr(allocator, "_read_locks", {}).get(observation.entry_id)
    if prior is None or prior[0].lockname != observation.lockname:
        return {}
    return {
        slot: code
        for slot, code in prior[1].items()
        if slot in observation.unreadable_slots
    }


def known_slots(
    allocator: DoorCodeAllocator, observation: CycleObservation
) -> frozenset[int]:
    """Return unreadable slots RC is clearing whose last-read code it knows.

    Keymaster masks a PIN RC emptied until the lock confirms the delete,
    so the slot can only still hold the code it showed before the clear.
    That code stays reserved instead of shutting the gate.
    """
    if observation.lockname is None or not observation.unreadable_slots:
        return frozenset()
    carried = _carried_codes(allocator, observation).keys()
    return frozenset(
        observation.unreadable_slots & observation.pending_clear_slots & carried
    )


def blocking_slots(
    allocator: DoorCodeAllocator,
    observation: CycleObservation,
    excluded: frozenset[int] = frozenset(),
) -> frozenset[int]:
    """Return the unreadable slots that shut an entry's adoption gate."""
    return frozenset(
        observation.unreadable_slots - excluded - known_slots(allocator, observation)
    )


def track_pending_adoption_slots(
    allocator: DoorCodeAllocator, entry_id: str, unreadable: frozenset[int]
) -> None:
    """Record unreadable slots blocking an entry's adoption, if any."""
    tracked = getattr(allocator, "_pending_adoption_slots", None)
    if tracked is None:
        return
    if unreadable:
        tracked[entry_id] = unreadable
    else:
        tracked.pop(entry_id, None)


def claimed_slots(
    allocator: DoorCodeAllocator, entry_id: str, lockname: str
) -> frozenset[int]:
    """Return slots on one lock claimed by one entry's registry owners."""
    return frozenset(
        owner.slot
        for record in allocator._registry.records.values()
        for owner in record.owners
        if owner.entry_id == entry_id
        and owner.lockname == lockname
        and owner.slot is not None
    )


def unaccounted_slots(
    allocator: DoorCodeAllocator,
    observation: CycleObservation,
    *,
    excluded: frozenset[int] = frozenset(),
) -> frozenset[int]:
    """Return unreadable slots not claimed, known or excluded."""
    if observation.lockname is None:
        return frozenset()
    claimed = claimed_slots(allocator, observation.entry_id, observation.lockname)
    return frozenset(
        observation.unreadable_slots
        - claimed
        - known_slots(allocator, observation)
        - excluded
    )
