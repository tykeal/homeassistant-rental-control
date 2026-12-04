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
from .registry import is_observed_alias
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
    (#942). ``releasing`` names owners treated as already released.
    """
    gone = {owner.identity_key for owner in owners} | set(releasing)
    shadowed = {
        owner.identity_key for owner in owners if slot_shadowed(record, owner, gone)
    }
    if (
        len(record.owners) > 1
        and len(shadowed) < len(owners)
        and not reissue._conflict_exempt(record, owners, forced_release)
    ):
        return "adoption_conflict"
    for owner in owners:
        if owner.identity_key in shadowed:
            continue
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
        if owner_still_programmed(
            record,
            owner,
            covered_observations,
            refresh_observed=refresh_observed,
        ):
            return "code_still_programmed"
    return None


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


def defer_unseen_alias_release(
    registry: AllocationRegistry,
    record: AllocationRecord,
    owner: AllocationOwner,
    observations: list[CycleObservation],
    active_keys: set[str],
) -> bool:
    """Record a vanished owner of a shared slot as unseen instead of releasing it.

    A slot holds one allocation fence, so of two owners standing for the
    same entry, lock and slot under different codes, such as an observed
    alias, at most one is fenced. While an active real owner keeps that
    slot, the protected registry proves the other's release from the slot's
    fence, but only against a stored snapshot that already shows it as no
    longer seen on the lock. The cycle that first stops seeing its code
    therefore only records that; a later cycle releases it.
    """
    if not owner.lock_observed or owner.lockname is None or owner.slot is None:
        return False
    if owner_still_programmed(record, owner, observations, refresh_observed=False):
        return False
    if not any(
        other_record is not record
        and other.entry_id == owner.entry_id
        and other.lockname == owner.lockname
        and other.slot == owner.slot
        and other.identity_key in active_keys
        and not is_observed_alias(other.identity_key)
        for other_record in registry.records.values()
        for other in other_record.owners
    ):
        return False
    owner.lock_observed = False
    return True
