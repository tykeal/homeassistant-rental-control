# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Stage the owner changes of one lock-link commit.

A lock-bound owner of the entry is released, re-keyed onto the confirmed
lock, or kept when already on the target lock. A switch to lockless
carries a checked-in guest's owner over as a lockless owner of the same
record instead, so the guest keeps their code (#1027).
"""

from __future__ import annotations

from typing import Any

from ..const import COORDINATOR
from ..const import DOMAIN
from .models import AllocationOwner
from .registry import AllocationRegistry
from .registry_lock_link_rules import rekeyed_identity


def checked_in_identities(hass: Any, rc_entry_id: str) -> frozenset[str]:
    """Return the identities of the entry's checked-in reservations.

    Only the entry's loaded coordinator knows which stay is checked in;
    without it nothing is carried and the switch releases as before.
    """
    domain_data = hass.data.get(DOMAIN)
    entry_data = domain_data.get(rc_entry_id) if isinstance(domain_data, dict) else None
    coordinator = entry_data.get(COORDINATOR) if isinstance(entry_data, dict) else None
    reservations = getattr(coordinator, "_latest_res_by_key", None)
    if not isinstance(reservations, dict):
        return frozenset()
    return frozenset(
        identity
        for identity, reservation in reservations.items()
        if getattr(reservation, "protected_active", False) is True
    )


def stage_lock_link_owners(
    candidate: AllocationRegistry,
    rc_entry_id: str,
    *,
    carried: frozenset[str],
    legacy_slug: str | None,
    target_key: str | None,
    keep_target: bool,
) -> None:
    """Release, re-key, keep or carry the entry's lock-bound owners."""
    for code in list(candidate.records):
        record = candidate.records[code]
        kept: list[AllocationOwner] = []
        for owner in record.owners:
            if owner.entry_id != rc_entry_id or owner.lockname is None:
                kept.append(owner)
            elif owner.identity_key in carried:
                owner.lockname = None
                owner.slot = None
                owner.lock_observed = False
                kept.append(owner)
            elif (
                legacy_slug is not None
                and target_key is not None
                and owner.lockname == legacy_slug
            ):
                owner.identity_key = rekeyed_identity(
                    owner.identity_key, legacy_slug, target_key
                )
                owner.lockname = target_key
                kept.append(owner)
            elif (
                keep_target and target_key is not None and owner.lockname == target_key
            ):
                kept.append(owner)
        if kept:
            record.owners = kept
        else:
            del candidate.records[code]
    candidate.rebuild_index()
