# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Decide whether shared door-code owners are safe to release."""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping

from . import reissue
from .models import AllocationOwner
from .models import AllocationRecord
from .models import CycleObservation
from .registry import AllocationRegistry
from .registry import slot_shadowed


def release_guard_reason(
    record: AllocationRecord,
    owners: list[AllocationOwner],
    observations: list[CycleObservation],
    *,
    refresh_observed: bool = True,
    forced_release: reissue.ForcedReleaseExemption | None = None,
    releasing: Collection[str] = (),
    required_keymaster_identities: Mapping[tuple[str, str], tuple[str, int] | None]
    | None = None,
) -> str | None:
    """Return why owners must be retained, or None when safe to release.

    An owner whose slot another remaining booking already stands for is
    released without the conflict, lock and programmed-code checks: the
    record, and with it the code's reservation, outlives it, so those
    checks would only ever pin a stale identity to the record for good
    (#942). An owner whose own slot a fresh read shows without the code,
    while another owner keeps the code reserved, is no conflict either:
    the read disproves its claim, so it is judged by that slot alone.
    Nor is a dead record, every owner of which is going and whose code
    fresh reads show on none of its slots (#1054). ``releasing`` names
    owners treated as already released.
    """
    gone = {owner.identity_key for owner in owners} | set(releasing)
    shadowed = {
        owner.identity_key for owner in owners if slot_shadowed(record, owner, gone)
    }
    dead = record_dead(record, observations, gone)
    read_cleared = {
        owner.identity_key
        for owner in owners
        if owner.identity_key not in shadowed
        and (dead or slot_read_cleared(record, owner, observations, gone))
    }
    if (
        len(record.owners) > 1
        and len(shadowed | read_cleared) < len(owners)
        and not reissue._conflict_exempt(record, owners, forced_release)
    ):
        return "adoption_conflict"
    return _owners_reason(
        record,
        [owner for owner in owners if owner.identity_key not in shadowed],
        observations,
        read_cleared,
        refresh_observed,
        required_keymaster_identities,
    )


def slot_read_cleared(
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
    gone: Collection[str] = (),
) -> bool:
    """Return whether a fresh read disproves an owner's claim to its slot.

    The owner's own managed slot was read and does not present the code,
    while another owner, not in ``gone``, keeps the code reserved and its
    slot was read too, with or without the code. Any copy of the code
    elsewhere stands for that owner, never this one. An owner whose slot
    went unread may still hold the code there, so the conflict stays.
    """
    if not _slot_read(record, owner, observations, presents=False):
        return False
    return any(
        other is not owner
        and other.identity_key not in gone
        and (
            _slot_read(record, other, observations, presents=True)
            or _slot_read(record, other, observations, presents=False)
        )
        for other in record.owners
    )


def record_dead(
    record: AllocationRecord,
    observations: list[CycleObservation],
    gone: Collection[str],
) -> bool:
    """Return whether fresh reads prove a going record's code is nowhere.

    Every owner is in ``gone`` and its own slot was read without the code,
    and no read of an owner's lock presents the code in any slot. No slot
    then holds a copy of the code for any owner to keep reserved.
    """
    return all(
        owner.identity_key in gone
        and _slot_read(record, owner, observations, presents=False)
        for owner in record.owners
    ) and not any(
        observation.lockname == owner.lockname
        and (
            record.code in observation.observed_codes
            or record.code in observation.slot_codes.values()
        )
        for owner in record.owners
        for observation in observations
    )


def _slot_read(
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
    *,
    presents: bool,
) -> bool:
    """Return whether the owner's slot was read with or without the code."""
    return (
        owner.lockname is not None
        and owner.slot is not None
        and any(
            observation.lockname == owner.lockname
            and owner.slot in observation.managed_slots
            and owner.slot not in observation.unreadable_slots
            and _presents(observation, owner.slot, record.code) is presents
            for observation in observations
        )
    )


def _presents(observation: CycleObservation, slot: int, code: str) -> bool:
    """Return whether the observation shows the code in the slot."""
    return (
        observation.slot_codes.get(slot) == code
        or observation.observed_codes.get(code) == slot
    )


def cleared_release_reason(
    record: AllocationRecord,
    owners: list[AllocationOwner],
    observations: list[CycleObservation],
    refresh_observed: bool,
    required_keymaster_identities: Mapping[tuple[str, str], tuple[str, int] | None]
    | None,
) -> str | None:
    """Return why unseen owners of a cleared slot must be retained.

    A slot cleared for stale owners no longer holds their copy of the code,
    though another slot may still present it for a current guest. Such an
    owner forms no conflict any more and, while that guest's owner keeps
    the code reserved, is judged by its own slot alone. One whose slot a
    remaining booking stands for again is released as in
    ``release_guard_reason``.
    """
    gone = {owner.identity_key for owner in owners}
    return _owners_reason(
        record,
        [owner for owner in owners if not slot_shadowed(record, owner, gone)],
        observations,
        gone,
        refresh_observed,
        required_keymaster_identities,
    )


def _owners_reason(
    record: AllocationRecord,
    owners: list[AllocationOwner],
    observations: list[CycleObservation],
    cleared_owners: Collection[str],
    refresh_observed: bool,
    required_keymaster_identities: Mapping[tuple[str, str], tuple[str, int] | None]
    | None,
) -> str | None:
    """Return why owners must be retained by lock evidence, or None."""
    for owner in owners:
        if required_keymaster_identities is not None and owner.lockname is not None:
            required = required_keymaster_identities.get(
                (owner.entry_id, owner.identity_key)
            )
            if required is None or not any(
                observation.entry_id == owner.entry_id
                and observation.lockname == owner.lockname
                and owner.slot in observation.managed_slots
                and observation.keymaster_entry_id == required[0]
                and observation.keymaster_generation == required[1]
                for observation in observations
            ):
                return "unverifiable_original_keymaster"
        covered_observations = [
            observation
            for observation in observations
            if (
                required_keymaster_identities is None
                or observation.entry_id == owner.entry_id
            )
            and observation.lockname == owner.lockname
            and owner.slot in observation.managed_slots
        ]
        if owner.lockname is not None and not covered_observations:
            return "unverifiable_lock"
        if _programmed(
            record, owner, covered_observations, cleared_owners, refresh_observed
        ):
            return "code_still_programmed"
    return None


def refresh_owner_observed(
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
) -> None:
    """Refresh observed state; a read of the owner's own slot decides it.

    Whether the code may still be programmed elsewhere is a separate
    release question, answered by ``owner_still_programmed``.
    """
    if _slot_read(record, owner, observations, presents=False):
        owner.lock_observed = False
        return
    owner_still_programmed(record, owner, observations)


def owner_still_programmed(
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
    *,
    refresh_observed: bool = True,
) -> bool:
    """Refresh and return whether an owner may still be programmed."""
    if owner.lockname is None:
        if refresh_observed:
            owner.lock_observed = False
        return False
    covered = False
    for observation in observations:
        if observation.lockname != owner.lockname:
            continue
        covered = True
        programmed = (
            record.code in observation.observed_codes
            or owner.slot in observation.unreadable_slots
        )
        if programmed:
            if refresh_observed:
                owner.lock_observed = True
            return True
    if covered:
        if refresh_observed:
            owner.lock_observed = False
        return False
    return owner.lock_observed


def _programmed(
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
    cleared_owners: Collection[str],
    refresh_observed: bool,
) -> bool:
    """Return whether an owner may still be programmed, by slot if cleared.

    Another slot may still present a cleared owner's code for a current
    guest, so only the cleared owner's own slot speaks for it, but only
    while an owner outside the cleared ones keeps the code reserved.
    """
    if owner.identity_key not in cleared_owners or all(
        other.identity_key in cleared_owners for other in record.owners
    ):
        return owner_still_programmed(
            record, owner, observations, refresh_observed=refresh_observed
        )
    presented = any(
        observation.lockname == owner.lockname
        and (
            owner.slot in observation.unreadable_slots
            or observation.slot_codes.get(owner.slot or 0) == record.code
            or observation.observed_codes.get(record.code) == owner.slot
        )
        for observation in observations
    )
    if refresh_observed:
        owner.lock_observed = presented
    return presented


def shared_slot_deferrals(
    registry: AllocationRegistry,
    entry_id: str,
    observations: list[CycleObservation],
    active_keys: set[str],
    fence_holders: Collection[str] = (),
    cleared_owners: Collection[str] = (),
) -> set[str]:
    """Record vanished owners of a shared slot as unseen and hold the slot.

    A slot holds one allocation fence, so of several owners standing for
    one entry, lock and slot, such as an observed alias, at most one is
    fenced. The protected registry proves an unfenced owner's release
    from that fence, which must survive or be resolved in the same
    transaction, and only against a stored snapshot that already shows
    the owner as no longer seen on the lock. When an inactive owner of
    such a slot first stops being seen, it is therefore only recorded as
    unseen, and every inactive owner of that slot is kept for this cycle
    so that they can be released together on a later one. An unfenced
    owner whose code is still shown only because a fenced sibling of the
    slot holds the same code is treated alike, since that sibling keeps
    the code reserved. A fenced owner
    is likewise kept while an unfenced sibling is still active, seen or
    shown on the slot again, because that sibling's release depends on
    its fence. A lone unfenced owner of a slot cleared for stale owners
    (``cleared_owners``) is treated as a shared one, since its release
    depends on that clear in the same way.
    """
    slots: dict[tuple[str, int], list[tuple[AllocationRecord, AllocationOwner]]] = {}
    for record in registry.records.values():
        for owner in record.owners:
            if (
                owner.entry_id == entry_id
                and not reissue.is_forced_release_hold(owner.identity_key)
                and owner.lockname is not None
                and owner.slot is not None
            ):
                slots.setdefault((owner.lockname, owner.slot), []).append(
                    (record, owner)
                )
    deferred: set[str] = set()
    for members in slots.values():
        if len(members) < 2 and members[0][1].identity_key not in cleared_owners:
            continue
        inactive = [
            (record, owner)
            for record, owner in members
            if owner.identity_key not in active_keys
        ]
        vanished = [
            owner
            for record, owner in inactive
            if owner.lock_observed
            and (
                not _programmed(record, owner, observations, cleared_owners, False)
                or (
                    owner.identity_key not in fence_holders
                    and any(
                        other is not owner and other.identity_key in fence_holders
                        for held, other in members
                        if held is record
                    )
                )
            )
        ]
        for owner in vanished:
            owner.lock_observed = False
        if vanished:
            deferred.update(owner.identity_key for _record, owner in inactive)
        elif any(
            owner.identity_key not in fence_holders
            and (
                owner.identity_key in active_keys
                or owner.lock_observed
                or _programmed(record, owner, observations, cleared_owners, False)
            )
            for record, owner in members
        ):
            deferred.update(
                owner.identity_key
                for _record, owner in inactive
                if owner.identity_key in fence_holders
            )
    return deferred


def holder_pinned(
    owner: AllocationOwner,
    holders: Collection[str],
    carried: Mapping[str, Collection[tuple[str, int]]],
    pinned: Collection[tuple[str | None, int | None]],
) -> bool:
    """Return whether a holder is kept for a retained owner it stands for.

    A fence holder stands for its own slot; a clear carrier also for every
    slot it cleared, wherever it has moved since.
    """
    if owner.identity_key not in holders:
        return False
    return (owner.lockname, owner.slot) in pinned or any(
        slot in pinned for slot in carried.get(owner.identity_key, ())
    )


def fence_holders_last(
    candidates: list[tuple[AllocationRecord, AllocationOwner]],
    fence_holders: Collection[str],
) -> list[tuple[AllocationRecord, AllocationOwner]]:
    """Order sweep candidates so fence holders are decided last.

    An unfenced owner's release is proven from its slot's fence, so its
    siblings are released first while that fence still stands, and the
    sweep then keeps a fence holder, unreported for the cycle, for as
    long as an unfenced owner of its slot is retained for any reason.
    """
    return sorted(
        candidates, key=lambda candidate: candidate[1].identity_key in fence_holders
    )
