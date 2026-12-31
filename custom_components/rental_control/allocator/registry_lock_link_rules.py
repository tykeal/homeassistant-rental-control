# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Authorize the owner changes of one lock-link transition.

A lock-link change (switch, confirm, add a lock, deferred link, heal)
releases or re-keys one RC entry's lock-bound records without contacting the
old lock, so there is no ``owner_released`` proof for them. These rules let
the protected validator accept exactly that change: only the entry whose
association change is newly appended, with every other entry's owners and
fences left byte-identical. A switch to lockless may also carry an owner
over as a lockless owner of the same record, so a checked-in guest keeps
their code (#1027).
"""

from __future__ import annotations

from typing import Any

from ..helpers import configured_lock_slug
from .association_references import ledger_owner_reference
from .association_transactions import AssociationTransaction
from .associations import AssociationChange
from .associations import AssociationMode

ASSOCIATION_RELEASED = "association_released"
_KEYED_SEGMENTS = frozenset({"observed", "reissued"})
_OwnerIndex = dict[str, tuple[dict[str, Any], dict[str, Any]]]


def authorized_lock_link_entries(
    prior_data: dict[str, Any], target_data: dict[str, Any]
) -> frozenset[str]:
    """Return the RC entries whose newly appended lock-link change is authorized."""
    changes = _new_changes(prior_data, target_data)
    if changes is None:
        return frozenset()
    return frozenset(
        rc_entry_id
        for rc_entry_id, change in changes.items()
        if _change_is_authorized(prior_data, target_data, change)
    )


def lock_link_transition_is_authorized(
    prior_data: dict[str, Any], target_data: dict[str, Any], rc_entry_id: str
) -> bool:
    """Return whether one entry's owner and fence changes are an authorized link."""
    return rc_entry_id in authorized_lock_link_entries(prior_data, target_data)


def rekeyed_identity(identity_key: str, old_key: str, new_key: str) -> str:
    """Rewrite the lock segment of an observed-alias or forced-release key."""
    parts = identity_key.split(":")
    if len(parts) == 5 and parts[1] in _KEYED_SEGMENTS and parts[3] == old_key:
        parts[3] = new_key
        return ":".join(parts)
    return identity_key


def _new_changes(
    prior_data: dict[str, Any], target_data: dict[str, Any]
) -> dict[str, AssociationChange] | None:
    """Index the association changes appended by this transaction per entry."""
    prior_records = prior_data.get("pending_config")
    target_records = target_data.get("pending_config")
    if not isinstance(prior_records, list) or not isinstance(target_records, list):
        return None
    changes: dict[str, AssociationChange] = {}
    for payload in target_records[len(prior_records) :]:
        transaction = AssociationTransaction.from_record(payload)
        if transaction is None:
            return None
        for change in transaction.changes:
            if change.rc_entry_id in changes:
                return None
            changes[change.rc_entry_id] = change
    return changes


def _owners(data: dict[str, Any]) -> _OwnerIndex | None:
    """Index serialized ledger owners by their opaque owner reference."""
    ledger = data.get("ledger")
    records = ledger.get("records") if isinstance(ledger, dict) else None
    if not isinstance(records, list):
        return None
    owners: _OwnerIndex = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("owners"), list):
            return None
        for owner in record["owners"]:
            if not isinstance(owner, dict):
                return None
            reference = ledger_owner_reference(data, record, owner)
            if reference is None or reference in owners:
                return None
            owners[reference] = (record, owner)
    return owners


def _split(owners: _OwnerIndex, rc_entry_id: str) -> tuple[_OwnerIndex, _OwnerIndex]:
    """Split owners into this entry's and everyone else's."""
    mine = {
        ref: item for ref, item in owners.items() if item[1]["entry_id"] == rc_entry_id
    }
    others = {
        ref: item for ref, item in owners.items() if item[1]["entry_id"] != rc_entry_id
    }
    return mine, others


def _target_key(change: AssociationChange) -> tuple[bool, str | None]:
    """Return whether the new tuple names a lock key, and that key."""
    if change.new.mode is AssociationMode.VERIFIED:
        return True, change.new.verified_keymaster_entry_id
    if change.new.mode is AssociationMode.EXPLICIT_LOCKLESS:
        return True, None
    return False, None


def _change_is_authorized(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    change: AssociationChange,
) -> bool:
    """Apply the release, confirm re-key and heal rules to one entry."""
    try:
        return _check_change(prior_data, target_data, change)
    except KeyError, TypeError, ValueError:
        return False


def _check_change(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    change: AssociationChange,
) -> bool:
    """Check one entry's change; malformed data raises and is rejected."""
    supported, target_key = _target_key(change)
    if not supported:
        return False
    rc_entry_id = change.rc_entry_id
    prior_owners = _owners(prior_data)
    target_owners = _owners(target_data)
    if prior_owners is None or target_owners is None:
        return False
    prior_mine, prior_others = _split(prior_owners, rc_entry_id)
    target_mine, target_others = _split(target_owners, rc_entry_id)
    if {ref: owner for ref, (_rec, owner) in prior_others.items()} != {
        ref: owner for ref, (_rec, owner) in target_others.items()
    }:
        return False
    prior_fences = _fences_for(prior_data, rc_entry_id)
    if prior_fences is None or not _fences_resolved(
        prior_data, target_data, rc_entry_id, prior_fences
    ):
        return False
    if _is_heal(change) and not _heal_is_valid(prior_mine, target_mine, target_key):
        return False
    legacy_slug = _confirm_slug(change)
    rekey_from = legacy_slug if legacy_slug is not None and not prior_fences else None
    carry = (
        change.new.mode is AssociationMode.EXPLICIT_LOCKLESS
        and change.old.mode is not AssociationMode.EXPLICIT_LOCKLESS
    )
    return _target_owners_are_valid(
        prior_mine, target_mine, target_key, rekey_from, carry=carry
    ) and all(
        ref in target_mine
        for ref, (_rec, owner) in prior_mine.items()
        if owner.get("lockname") is None
    )


def _fences_for(data: dict[str, Any], rc_entry_id: str) -> list[dict[str, Any]] | None:
    """Return one entry's active fences."""
    fences = data.get("pending_fences")
    if not isinstance(fences, list):
        return None
    return [fence for fence in fences if fence["rc_entry_id"] == rc_entry_id]


def _fences_resolved(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
    rc_entry_id: str,
    prior_fences: list[dict[str, Any]],
) -> bool:
    """Require every fence of the entry to be tombstoned association_released."""
    other_prior = [
        fence
        for fence in prior_data["pending_fences"]
        if fence["rc_entry_id"] != rc_entry_id
    ]
    target_fences = target_data["pending_fences"]
    if other_prior != target_fences:
        return False
    prior_ids = {item["tombstone_id"] for item in prior_data["tombstones"]}
    new_tombstones = [
        item
        for item in target_data["tombstones"]
        if item["tombstone_id"] not in prior_ids
    ]
    return all(
        item["rc_entry_id"] == rc_entry_id
        and item["resolution_kind"] == ASSOCIATION_RELEASED
        and item["resolved_transaction_id"] == target_data["transaction_id"]
        and item["resolved_generation"] == target_data["generation"]
        for item in new_tombstones
    ) and sorted(item["fence_id"] for item in new_tombstones) == sorted(
        fence["fence_id"] for fence in prior_fences
    )


def _is_heal(change: AssociationChange) -> bool:
    """Return whether a change re-commits the same verified lock."""
    return (
        change.old.mode is AssociationMode.VERIFIED
        and change.new.mode is AssociationMode.VERIFIED
        and change.old.verified_keymaster_entry_id
        == change.new.verified_keymaster_entry_id
    )


def _heal_is_valid(
    prior_mine: _OwnerIndex, target_mine: _OwnerIndex, target_key: str | None
) -> bool:
    """A heal must drop misplaced records and leave no lock-bound owner."""
    return any(
        owner.get("lockname") is not None and owner.get("lockname") != target_key
        for _rec, owner in prior_mine.values()
    ) and not any(
        owner.get("lockname") is not None for _rec, owner in target_mine.values()
    )


def _confirm_slug(change: AssociationChange) -> str | None:
    """Return the legacy slug a confirm may re-key from, if any."""
    if (
        change.old.mode is not AssociationMode.LEGACY_UNRESOLVED
        or change.new.mode is not AssociationMode.VERIFIED
    ):
        return None
    return configured_lock_slug(change.old.legacy_lock_selection_raw)


def _target_owners_are_valid(
    prior_mine: _OwnerIndex,
    target_mine: _OwnerIndex,
    target_key: str | None,
    rekey_from: str | None,
    *,
    carry: bool = False,
) -> bool:
    """Every remaining owner is unchanged, re-keyed or carried into the target."""
    used: set[str] = set()
    for reference, (record, owner) in target_mine.items():
        lockname = owner.get("lockname")
        if lockname is not None and lockname != target_key:
            return False
        if reference in prior_mine:
            continue
        if carry and lockname is None:
            source = _carry_source(prior_mine, record, owner)
        elif rekey_from is None or target_key is None:
            return False
        else:
            source = _rekey_source(prior_mine, record, owner, rekey_from, target_key)
        if source is None or source in used:
            return False
        used.add(source)
    return True


def _same_record(prior_record: dict[str, Any], record: dict[str, Any]) -> bool:
    """Return whether two serialized records hold the same code record."""
    return all(
        prior_record.get(field) == record.get(field)
        for field in (
            "encoded_code",
            "encoding_salt_value",
            "encoding_salt_source",
            "code_length",
            "created_at",
        )
    )


def _carry_source(
    prior_mine: _OwnerIndex, record: dict[str, Any], owner: dict[str, Any]
) -> str | None:
    """Find the lock-bound owner this lockless one was carried over from."""
    for reference, (prior_record, prior_owner) in prior_mine.items():
        if prior_owner.get("lockname") is None or not _same_record(
            prior_record, record
        ):
            continue
        expected = dict(prior_owner)
        expected.update(lockname=None, slot=None, lock_observed=False)
        if expected == owner:
            return reference
    return None


def _rekey_source(
    prior_mine: _OwnerIndex,
    record: dict[str, Any],
    owner: dict[str, Any],
    old_key: str,
    new_key: str,
) -> str | None:
    """Find the prior owner this one was re-keyed from, changing only the lock."""
    for reference, (prior_record, prior_owner) in prior_mine.items():
        if prior_owner.get("lockname") != old_key or not _same_record(
            prior_record, record
        ):
            continue
        expected = dict(prior_owner)
        expected["lockname"] = new_key
        expected["identity_key"] = rekeyed_identity(
            prior_owner["identity_key"], old_key, new_key
        )
        if expected == owner:
            return reference
    return None
