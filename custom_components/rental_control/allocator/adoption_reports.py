# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""User-facing reports for shared door-code adoption problems.

These reports have two audiences and say different things to each.
The log is read by a maintainer chasing a bug, so it keeps the entry
id, the identity key and the code_ref.  The notification is read by
the person running the property, who knows their configuration as a
named entry, a lock and a slot number, so it says that instead and
keeps one masked code_ref as the handle tying it back to the log.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Sequence
from functools import partial
import hashlib
import logging
import sys
from typing import TYPE_CHECKING

from homeassistant.components.persistent_notification import async_create
from homeassistant.components.persistent_notification import async_dismiss

from ..const import NAME
from . import code_origin
from . import conflict_notices
from . import entry_info
from .conflict_notices import CONFLICT_NOTIFICATION_PREFIX
from .conflict_notices import conflict_notification_id
from .models import AdoptionRequest
from .models import AllocationOwner
from .models import AllocationRecord
from .registry import SlotKey
from .registry import issuance_owners
from .registry import physical_slots
from .registry_mutation import after_commit

if TYPE_CHECKING:
    from .allocator import DoorCodeAllocator

_LOGGER = logging.getLogger(__name__)
_CONFLICT_NOTIFICATION_ID = CONFLICT_NOTIFICATION_PREFIX
_LAST_FOUR_CODE_LENGTH = 4

__all__ = [
    "ConflictVerdict",
    "clear_identity_mismatches",
    "conflict_notification_id",
    "identity_mismatch_notification_id",
    "rejudge_conflicts",
    "report_adoption_conflict",
    "report_identity_mismatch",
]

#: The physical slots a shared code was last judged for, and whether
#: that judgement found the sharing explained.
ConflictVerdict = tuple[frozenset[SlotKey], bool]


def _conflict_is_expected(
    allocator: DoorCodeAllocator,
    record: AllocationRecord,
    owners: Sequence[AllocationOwner] | None = None,
) -> bool:
    """Return whether every owner of a shared code is explained by it.

    Under the ``last_four`` generator the code *is* the guest's last
    four phone digits, so two owners holding one code means one phone
    number, which in practice means one guest moving between units at
    the same property. That is the generator working as specified, and
    the report says "no code was rotated" because there is nothing to
    act on, so it is suppressed to an INFO log line.

    Suppression requires *every* owner's entry to use ``last_four``.
    A record shared between a ``last_four`` entry and a ``date_based``
    one is not explained by the generator: the date_based entry picked
    that code from the shared code space, which is the allocator
    problem the notification exists to surface, so the mixed case still
    notifies. An entry whose generator cannot be determined at all -
    deleted, unloaded or carrying no configuration - counts as "not
    known to be last_four", so an undeterminable owner also notifies.
    Silence is only ever chosen on positive evidence.

    Configuration alone is not that evidence.
    ``generate_slot_code`` uses the phone digits only when the
    configured code length is four, and falls back to date-based codes
    silently both when it is not and when the reservation text carries
    no phone number at all. Either way the entry still reports
    ``last_four``. The second case stopped being hypothetical when
    Booking.com dropped phone information from its feeds, and at a code
    length of four a date-based code is only ``start_day + end_day``, so
    two such entries colliding is likely - and is exactly the collision
    this report exists to raise (issue #861). Each owner must therefore
    show that its own reservation's phone digits really are the shared
    code.

    The shared code itself must also be four digits long. A phone
    derived code never is anything else, so a longer shared code was
    produced some other way and is not explained by the generator.

    ``owners`` narrows the judgement to the given owners and defaults to
    every owner of the record.
    """
    judged = record.owners if owners is None else owners
    return (
        bool(judged)
        and record.code_length == _LAST_FOUR_CODE_LENGTH
        and all(
            entry_info.uses_last_four(allocator.hass, owner.entry_id)
            and code_origin.owner_code_is_phone_derived(allocator.hass, owner, record)
            for owner in judged
        )
    )


def _verdict(owners: Sequence[AllocationOwner], explained: bool) -> ConflictVerdict:
    """Return the comparable verdict for one judgement of a shared code."""
    return (physical_slots(owners), explained)


def _evidence_settled(
    allocator: DoorCodeAllocator, owners: Sequence[AllocationOwner]
) -> bool:
    """Return whether every owner's entry can vouch for its code now.

    An enabled entry that has not yet run a cycle since it was loaded
    has published no phone evidence, so judging it would read as
    "unexplained" and raise a false report during startup. Its first
    cycle judges the record instead. An entry that is deleted or
    disabled never publishes evidence, and is judged as it stands.
    """
    for owner in owners:
        if code_origin.has_cycle_evidence(owner.entry_id):
            continue
        entry = entry_info.config_entry(allocator.hass, owner.entry_id)
        if entry is not None and getattr(entry, "disabled_by", None) is None:
            return False
    return True


def rejudge_conflicts(
    allocator: DoorCodeAllocator, entry_id: str, *, can_withdraw: bool = True
) -> None:
    """Re-judge the shared codes this entry holds, once per cycle.

    Reporting a conflict only as an owner joins left two holes (#870):
    a conflict silenced at formation under an earlier, wrong rule was
    never reconsidered, and one whose explanation later decayed - say,
    a feed that stopped carrying phone numbers - was never reported.

    Each shared code is therefore judged again on every cycle of an
    entry holding it, after that cycle's evidence is published. The
    last verdict is remembered per ``code_ref`` and only a changed
    verdict is announced, while the announcement itself is persisted,
    so a conflict is reported once rather than on every refresh or
    restart. A code no longer in conflict has its notification
    withdrawn. Aliases and holds do not form booking conflicts, but a
    previously announced physical conflict remains live while they occupy
    distinct slots.
    """
    verdicts: dict[str, ConflictVerdict] = allocator._conflict_verdicts
    conflicts = {record.code_ref: record for record in allocator._registry.conflicts()}
    for code_ref in set(verdicts) - set(conflicts):
        del verdicts[code_ref]
    live = {
        record.code_ref
        for record in allocator._registry.records.values()
        if len(physical_slots(record.owners)) > 1
    }
    if can_withdraw:
        conflict_notices.withdraw_resolved(allocator, live)
    for code_ref, record in conflicts.items():
        owners = issuance_owners(record)
        if not any(owner.entry_id == entry_id for owner in owners):
            continue
        if not _evidence_settled(allocator, owners):
            continue
        explained = _conflict_is_expected(allocator, record, owners)
        verdict = _verdict(owners, explained)
        if (
            explained
            and can_withdraw
            and physical_slots(record.owners) == physical_slots(owners)
        ):
            conflict_notices.withdraw(allocator, code_ref)
        if verdicts.get(code_ref) == verdict:
            continue
        verdicts[code_ref] = verdict
        _announce_conflict(
            allocator, record, explained, owners, claim_slots=physical_slots(owners)
        )


def report_adoption_conflict(
    allocator: DoorCodeAllocator,
    record: AllocationRecord,
) -> None:
    """Log and notify that an observed code has multiple owners.

    Owners on one physical slot are one code in one place, so a record
    whose owners collapse to a single slot is no conflict at all (#942).
    Between bookings, only issuance owners are judged and the verdict is
    remembered for re-judgement, so an alias or hold without phone
    evidence cannot make otherwise explained sharing look unexplained.
    A code recorded for one booking and an alias or hold at another
    location is announced as it forms and tracked until the registry no
    longer records multiple locations.
    """
    owners = issuance_owners(record)
    if len(physical_slots(owners)) < 2:
        if len(physical_slots(record.owners)) < 2:
            return
        explained = _conflict_is_expected(allocator, record)
        _announce_conflict(
            allocator,
            record,
            explained,
            record.owners,
            claim_slots=physical_slots(record.owners),
        )
        return
    explained = _conflict_is_expected(allocator, record, owners)
    verdict = _verdict(owners, explained)
    if explained and allocator._conflict_verdicts.get(record.code_ref) == verdict:
        return
    allocator._conflict_verdicts[record.code_ref] = verdict
    _announce_conflict(
        allocator, record, explained, owners, claim_slots=physical_slots(owners)
    )


def _announce_conflict(
    allocator: DoorCodeAllocator,
    record: AllocationRecord,
    explained: bool,
    owners: Sequence[AllocationOwner],
    *,
    claim_slots: frozenset[SlotKey],
) -> None:
    """Log a shared code, and notify unless its sharing is explained.

    Announcements are deduplicated and persisted by physical slot set.
    """
    if explained:
        _LOGGER.info(
            "Shared code_ref %s has %d owners, which is expected under the "
            "last_four generator because the code is the guest's "
            "phone digits. No code was rotated.",
            record.code_ref,
            len(record.owners),
        )
        return
    if not conflict_notices.claim(allocator, record.code_ref, claim_slots):
        _LOGGER.debug("Shared code_ref conflict was already reported")
        return
    _LOGGER.warning(
        "Shared code registry adoption conflict for code_ref %s affecting %d owners. "
        "No code was rotated.",
        record.code_ref,
        len(record.owners),
    )
    places = "\n".join(
        f"- {line}" for line in conflict_notices.describe_slots(allocator, owners)
    )
    _notify(
        allocator,
        (
            f"Rental Control found one door code recorded against multiple "
            f"locations:\n\n{places}\n\nThe code was left in place and "
            f"nothing was rotated. Search the Home Assistant log for "
            f"code_ref {record.code_ref} for the full details."
        ),
        title=f"{NAME} code registry conflict",
        notification_id=conflict_notification_id(record.code_ref),
    )


def identity_mismatch_notification_id(
    entry_id: str, identity_key: str, observed_ref: str
) -> str:
    """Return the persistent notification id for one booking's mismatch.

    Each booking gets its own notification, because the text names its
    slot; the booking is hashed so the id carries no booking identity.
    """
    booking = hashlib.sha256(f"{entry_id}:{identity_key}".encode()).hexdigest()[:8]
    return f"{_CONFLICT_NOTIFICATION_ID}_identity_{observed_ref}_{booking}"


def report_identity_mismatch(
    allocator: DoorCodeAllocator,
    request: AdoptionRequest,
    existing: AllocationRecord,
    observed_ref: str,
) -> None:
    """Log and notify, once, that a booking's lock code differs from its record.

    The mismatch is seen again on every refresh for as long as it lasts,
    so it is reported once per entry, booking and observed code. The log
    line names the entry, lock, slot and both code_refs so that the
    notification's code_ref can be found in it; no code is ever logged.
    """
    mismatch = (request.entry_id, request.identity_key, observed_ref)
    if mismatch in allocator._reported_identity_mismatches:
        _LOGGER.debug(
            "Identity mismatch for observed code_ref %s was already reported",
            observed_ref,
        )
        return
    allocator._reported_identity_mismatches.add(mismatch)
    where = entry_info.describe_slot(
        allocator.hass, request.entry_id, request.lockname, request.slot
    )
    _LOGGER.warning(
        "The code on the lock for a booking in %s (entry_id %s, lock %s, "
        "slot %s) is observed code_ref %s, but the code registry recorded "
        "code_ref %s for that booking. The observed code was kept and will "
        "not be rotated. If the code was changed on the lock on purpose no "
        "action is needed; otherwise use the force_reissue service for this "
        "slot to replace it.",
        where,
        request.entry_id,
        request.lockname,
        request.slot,
        observed_ref,
        existing.code_ref,
    )
    _notify(
        allocator,
        (
            f"Rental Control found a different door code on the lock than "
            f"the one it recorded for a booking in {where}. The code on the "
            f"lock was kept and nothing was rotated. Search the Home "
            f"Assistant log for code_ref {observed_ref} for the full "
            "details."
        ),
        title=f"{NAME} code registry identity mismatch",
        notification_id=identity_mismatch_notification_id(*mismatch),
    )


def clear_identity_mismatches(
    allocator: DoorCodeAllocator, entry_id: str, identity_keys: Collection[str]
) -> None:
    """Forget a booking's reported mismatches once its codes agree again.

    ``identity_keys`` holds the booking's current and earlier
    fingerprints, so a report made before the booking was rekeyed is
    forgotten too. A later mismatch for the booking is then reported
    afresh, and the resolved reports' notifications are withdrawn.
    """
    reported = getattr(allocator, "_reported_identity_mismatches", None)
    if not reported:
        return
    resolved = {
        mismatch
        for mismatch in reported
        if mismatch[0] == entry_id and mismatch[1] in identity_keys
    }
    if not resolved:
        return
    reported -= resolved
    for mismatch in resolved:
        after_commit(
            allocator,
            partial(
                async_dismiss,
                allocator.hass,
                identity_mismatch_notification_id(*mismatch),
            ),
        )


def _notify(allocator: DoorCodeAllocator, message: str, **kwargs: str) -> None:
    """Create a notification, honoring tests patched on the allocator module."""
    allocator_module = sys.modules.get(
        "custom_components.rental_control.allocator.allocator"
    )
    create = getattr(allocator_module, "async_create", async_create)
    after_commit(
        allocator,
        lambda: create(allocator.hass, message, **kwargs),
    )
