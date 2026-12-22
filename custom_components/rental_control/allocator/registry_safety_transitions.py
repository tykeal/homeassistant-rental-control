# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Validate protected-fence transitions against the actual prior snapshot."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .association_references import ledger_allocation_references
from .association_references import ledger_owner_reference
from .registry import is_observed_alias
from .registry_association_transitions import same_slot_alias_transfer_is_safe
from .registry_association_transitions import validate_association_history
from .registry_lock_link_rules import authorized_lock_link_entries
from .registry_owner_release_proofs import release_is_proven as _release_is_proven
from .registry_owner_release_proofs import serialized_owners as _serialized_owners
from .registry_safety_models import validate_snapshot_structure
from .reissue_holds import forced_release_hold_key


def _fence_matches_tombstone(fence: dict[str, Any], tombstone: dict[str, Any]) -> bool:
    """Compare every immutable original-fence field with its tombstone."""
    return all(
        fence[fence_field] == tombstone[tombstone_field]
        for fence_field, tombstone_field in (
            ("fence_id", "fence_id"),
            ("original_km_entry_id", "original_km_entry_id"),
            ("slot", "slot"),
            ("rc_entry_id", "rc_entry_id"),
            ("owner_ref", "owner_ref"),
            ("allocation_ref", "allocation_ref"),
            ("created_transaction_id", "created_transaction_id"),
            ("created_generation", "created_generation"),
            ("fence_type", "fence_type"),
        )
    )


def validate_snapshot_transition(
    prior_data: dict[str, Any] | None,
    target_data: dict[str, Any],
) -> bool:
    """Require the target to preserve or exactly resolve prior safety records.

    Both snapshots must already pass their complete v2 shape validation. This
    cross-record check is called after reading the actual predecessor while
    both allocator and process locks are held.
    """
    return failed_transition_check(prior_data, target_data) is None


def failed_transition_check(
    prior_data: dict[str, Any] | None,
    target_data: dict[str, Any],
) -> str | None:
    """Name the first transition sub-check a target fails, or None if valid.

    The fixed names are ``structure``, ``new_fences``, ``ledger``,
    ``association`` and ``fence``; they carry no code or guest data.
    """
    if not validate_snapshot_structure(target_data) or (
        prior_data is not None and not validate_snapshot_structure(prior_data)
    ):
        return "structure"
    if not _new_fences_are_current(prior_data, target_data):
        return "new_fences"
    if prior_data is None:
        return None
    if "ledger" in prior_data and "ledger" in target_data:
        if not _validate_ledger_transition(prior_data, target_data):
            return "ledger"
        if not validate_association_history(prior_data, target_data):
            return "association"
    if not _validate_fence_transition(prior_data, target_data):
        return "fence"
    return None


def unproven_owner_releases(
    prior_data: dict[str, Any],
    target_data: dict[str, Any],
) -> tuple[int, tuple[str, ...]]:
    """Count released prior owners and list short refs of unproven ones.

    Only opaque salted owner references are returned, truncated for logs.
    """
    prior_owners = _serialized_owners(prior_data)
    target_owners = _serialized_owners(target_data)
    released = [
        (reference, record, owner)
        for reference, (record, owner) in prior_owners.items()
        if reference not in target_owners
    ]
    unproven = tuple(
        sorted(
            reference[:8]
            for reference, record, owner in released
            if not _release_is_proven(
                prior_data, target_data, reference, (record, owner), target_owners
            )
        )
    )
    return len(released), unproven


def _new_fences_are_current(
    prior_data: dict[str, Any] | None, target_data: dict[str, Any]
) -> bool:
    """Require each newly introduced fence to name this exact commit."""
    prior_fence_ids = (
        {record["fence_id"] for record in prior_data["pending_fences"]}
        if prior_data is not None
        else set()
    )
    return all(
        fence["fence_id"] in prior_fence_ids
        or (
            fence["created_transaction_id"] == target_data["transaction_id"]
            and fence["created_generation"] == target_data["generation"]
        )
        for fence in target_data["pending_fences"]
    )


def _validate_fence_transition(
    prior_data: dict[str, Any], target_data: dict[str, Any]
) -> bool:
    """Preserve old fences or resolve them to exact immutable tombstones."""
    prior_fences = prior_data["pending_fences"]
    prior_tombstones = prior_data["tombstones"]
    target_fences = target_data["pending_fences"]
    target_tombstones = target_data["tombstones"]
    target_transaction_id = target_data["transaction_id"]
    target_generation = target_data["generation"]
    prior_fences_by_id = {record["fence_id"]: record for record in prior_fences}
    target_fences_by_id = {record["fence_id"]: record for record in target_fences}
    target_tombstones_by_id = {
        record["tombstone_id"]: record for record in target_tombstones
    }
    target_tombstones_by_fence = {
        record["fence_id"]: record for record in target_tombstones
    }
    prior_tombstone_ids = {record["tombstone_id"] for record in prior_tombstones}

    for prior_tombstone in prior_tombstones:
        if target_tombstones_by_id.get(prior_tombstone["tombstone_id"]) != (
            prior_tombstone
        ):
            return False

    for tombstone in target_tombstones:
        if tombstone["tombstone_id"] in prior_tombstone_ids:
            continue
        original_fence = prior_fences_by_id.get(tombstone["fence_id"])
        if (
            original_fence is None
            or tombstone["fence_id"] in target_fences_by_id
            or not _fence_matches_tombstone(original_fence, tombstone)
            or tombstone["resolved_transaction_id"] != target_transaction_id
            or tombstone["resolved_generation"] != target_generation
        ):
            return False

    for prior_fence in prior_fences:
        fence_id = prior_fence["fence_id"]
        target_fence = target_fences_by_id.get(fence_id)
        if target_fence is not None:
            if target_fence != prior_fence or fence_id in target_tombstones_by_fence:
                return False
            continue
        tombstone = target_tombstones_by_fence.get(fence_id)
        if (
            tombstone is None
            or not _fence_matches_tombstone(prior_fence, tombstone)
            or tombstone["resolved_transaction_id"] != target_transaction_id
            or tombstone["resolved_generation"] != target_generation
        ):
            return False
    return True


def _owners_by_identity(data: dict[str, Any]) -> dict[tuple[str, str], str]:
    """Map each exact config-entry owner identity to its opaque reference."""
    indexed: dict[tuple[str, str], str] = {}
    for reference, (_record, owner) in _serialized_owners(data).items():
        key = (owner["entry_id"], owner["identity_key"])
        if key in indexed:
            return {}
        indexed[key] = reference
    return indexed


def snapshot_requires_owner_authorization(
    prior_data: dict[str, Any] | None,
    target_data: dict[str, Any],
) -> bool:
    """Detect any prior owner reference absent from the requested snapshot."""
    if prior_data is None:
        return False
    prior_owners = _serialized_owners(prior_data)
    target_owners = _serialized_owners(target_data)
    prior_count = sum(
        len(record["owners"]) for record in prior_data["ledger"]["records"]
    )
    target_count = sum(
        len(record["owners"]) for record in target_data["ledger"]["records"]
    )
    if len(prior_owners) != prior_count or len(target_owners) != target_count:
        return True
    return not prior_owners.keys() <= target_owners.keys()


def authorize_snapshot_owner_transition(
    prior_data: dict[str, Any] | None,
    target_data: dict[str, Any],
    authorizer: Callable[[], bool] | None,
) -> bool:
    """Run a supplied release guard only when prior owners would change."""
    try:
        if not snapshot_requires_owner_authorization(prior_data, target_data):
            return True
        return callable(authorizer) and authorizer() is True
    except Exception:
        return False


def _validate_ledger_transition(
    prior_data: dict[str, Any], target_data: dict[str, Any]
) -> bool:
    """Guard owner loss with exact release proof, while allowing live updates.

    Ordinary observation fields, exclusions, additions, and guarded location
    changes may evolve. A prior owner may not disappear or move unless its
    allocation fence is resolved by an exact ``owner_released`` tombstone in
    this target transaction. Association rebind history separately retains
    known-original-entry claims in immutable holds. An unfenced, unobserved
    owner may also go while its slot's surviving fence still protects it
    (see ``registry_owner_release_proofs``), or move to a slot fenced in
    this transaction (see ``unfenced_relocation``). An entry whose newly
    appended lock-link change passes ``registry_lock_link_rules`` may release
    or re-key its own lock-bound owners without that proof.
    """
    prior_ledger = prior_data["ledger"]
    target_ledger = target_data["ledger"]
    if prior_ledger["code_ref_salt"] != target_ledger["code_ref_salt"]:
        return False
    prior_owners = _serialized_owners(prior_data)
    target_owners = _serialized_owners(target_data)
    target_by_identity = _owners_by_identity(target_data)
    prior_owner_count = sum(len(record["owners"]) for record in prior_ledger["records"])
    target_owner_count = sum(
        len(record["owners"]) for record in target_ledger["records"]
    )
    if (
        len(prior_owners) != prior_owner_count
        or len(target_owners) != target_owner_count
    ):
        return False

    lock_link_entries: frozenset[str] | None = None

    # Existing owner references retain their immutable provenance. Runtime
    # observation timestamps and observed-state flags may be refreshed.
    for reference, (prior_record, prior_owner) in prior_owners.items():
        target = target_owners.get(reference)
        if target is not None:
            target_record, target_owner = target
            if (
                target_record["encoding_salt_source"]
                != prior_record["encoding_salt_source"]
                or target_record["code_length"] != prior_record["code_length"]
                or target_record["created_at"] != prior_record["created_at"]
                or any(
                    target_owner[key] != prior_owner[key]
                    for key in ("entry_id", "identity_key", "origin", "first_seen")
                )
            ):
                return False
            continue
        if lock_link_entries is None:
            lock_link_entries = authorized_lock_link_entries(prior_data, target_data)
        if prior_owner["entry_id"] in lock_link_entries:
            continue
        if not _release_is_proven(
            prior_data,
            target_data,
            reference,
            (prior_record, prior_owner),
            target_owners,
        ):
            return False
        if is_observed_alias(prior_owner["identity_key"]):
            alias_transfer = same_slot_alias_transfer_is_safe(
                prior_data,
                target_data,
                prior_record,
                prior_owner,
            )
            if alias_transfer is False:
                return False
        replacement_reference = target_by_identity.get(
            (prior_owner["entry_id"], prior_owner["identity_key"])
        )
        if replacement_reference is not None:
            target_record, target_owner = target_owners[replacement_reference]
            if any(
                target_owner[key] != prior_owner[key]
                for key in ("entry_id", "identity_key", "origin", "first_seen")
            ) and not _is_fenced_rotation(
                target_data, prior_record, prior_owner, target_owner, target_owners
            ):
                return False
            if not any(
                fence["fence_type"] == "allocation"
                and fence["owner_ref"] == replacement_reference
                and fence["created_transaction_id"] == target_data["transaction_id"]
                and fence["created_generation"] == target_data["generation"]
                for fence in target_data["pending_fences"]
            ):
                return False
            if (
                target_record["encoding_salt_source"]
                != prior_record["encoding_salt_source"]
            ):
                return False
    return True


def _is_fenced_rotation(
    target_data: dict[str, Any],
    prior_record: dict[str, Any],
    prior_owner: dict[str, Any],
    replacement: dict[str, Any],
    target_owners: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> bool:
    """Distinguish a fresh issuance from an owner move or provenance edit."""
    entry_id = prior_owner["entry_id"]
    identity = prior_owner["identity_key"]
    lockname = prior_owner["lockname"]
    slot = prior_owner["slot"]
    if (
        lockname is None
        or slot is None
        or (replacement["lockname"], replacement["slot"]) != (lockname, slot)
    ):
        return False

    hold_key = forced_release_hold_key(identity, entry_id, lockname, slot)
    hold_reference = ledger_owner_reference(
        target_data, prior_record, {**prior_owner, "identity_key": hold_key}
    )
    if hold_reference is None or hold_reference not in target_owners:
        return False
    hold_record, hold_owner = target_owners[hold_reference]
    if any(
        hold_record[key] != prior_record[key]
        for key in ("encoding_salt_source", "code_length", "created_at")
    ) or any(hold_owner[key] != prior_owner[key] for key in ("origin", "first_seen")):
        return False

    # Keep an exact fence on the old code until the normal release guard
    # can account for its disappearance, and fence the replacement's write.
    for key in (hold_key, identity):
        refs = ledger_allocation_references(target_data, entry_id, key)
        if refs is None or not any(
            fence["fence_type"] == "allocation"
            and fence["owner_ref"] == refs[0]
            and fence["allocation_ref"] == refs[1]
            and fence["rc_entry_id"] == entry_id
            and fence["original_km_entry_id"] == lockname
            and fence["slot"] == slot
            and fence["created_transaction_id"] == target_data["transaction_id"]
            and fence["created_generation"] == target_data["generation"]
            for fence in target_data["pending_fences"]
        ):
            return False
    return True
