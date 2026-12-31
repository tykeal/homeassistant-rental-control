# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Accept/reject matrix for lock-link owner transitions."""

from __future__ import annotations

import copy
from typing import Any

from custom_components.rental_control.allocator.association_references import (
    ledger_owner_reference,
)
from custom_components.rental_control.allocator.association_transactions import (
    AssociationTransaction,
)
from custom_components.rental_control.allocator.association_transactions import (
    association_storage_record,
)
from custom_components.rental_control.allocator.associations import AssociationChange
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import AllocationRecord
from custom_components.rental_control.allocator.registry import AllocationRegistry
from custom_components.rental_control.allocator.registry_lock_link_rules import (
    lock_link_transition_is_authorized,
)
from custom_components.rental_control.allocator.registry_lock_link_rules import (
    rekeyed_identity,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    PendingSlotFence,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    resolve_fence_to_tombstone,
)
from custom_components.rental_control.allocator.registry_safety_transitions import (
    validate_snapshot_transition,
)
from custom_components.rental_control.allocator.store import serialize_registry_ledger

SALT = "persisted-code-reference-salt"
PRIOR_TX = "a" * 32
TX = "b" * 32
OLD_TX = "c" * 32
E = "rc_e"
OTHER = "rc_other"
NOW = "2026-11-21T00:00:00+00:00"


def _owner(
    entry_id: str,
    identity: str,
    lockname: str | None,
    slot: int | None,
    *,
    observed: bool = False,
) -> AllocationOwner:
    """Return one test owner."""
    return AllocationOwner(
        entry_id=entry_id,
        identity_key=identity,
        origin=AllocationOrigin.ADOPTED,
        lockname=lockname,
        slot=slot,
        lock_observed=observed,
        first_seen=NOW,
        last_seen=NOW,
    )


def _registry(*records: tuple[str, list[AllocationOwner]]) -> AllocationRegistry:
    """Build a registry from (code, owners) pairs."""
    return AllocationRegistry(
        records={
            code: AllocationRecord(
                code=code,
                code_ref=f"ref-{code}",
                encoding_salt_value=owners[0].entry_id,
                owners=copy.deepcopy(owners),
                created_at=NOW,
                updated_at=NOW,
            )
            for code, owners in records
        },
        code_ref_salt=SALT,
    )


def _data(
    registry: AllocationRegistry,
    *,
    transaction_id: str,
    generation: int,
    associations: dict[str, AssociationTuple],
) -> dict[str, Any]:
    """Serialize one complete protected snapshot."""
    return {
        "schema_version": 2,
        "transaction_id": transaction_id,
        "generation": generation,
        "ledger": serialize_registry_ledger(registry),
        "exclusions": [],
        "associations": [
            association_storage_record(entry, item)
            for entry, item in associations.items()
        ],
        "attestations": [],
        "pending_fences": [],
        "holds": [],
        "tombstones": [],
        "pending_config": [],
    }


def _owner_ref(data: dict[str, Any], identity: str) -> str:
    """Return the opaque reference of one owner in a snapshot."""
    for record in data["ledger"]["records"]:
        for owner in record["owners"]:
            if owner["identity_key"] == identity:
                reference = ledger_owner_reference(data, record, owner)
                assert reference is not None
                return reference
    raise AssertionError(identity)


def _fence(
    data: dict[str, Any],
    entry_id: str,
    identity: str,
    *,
    fence_id: str,
    km: str = "km_a",
    slot: int = 1,
    fence_type: str = "allocation",
) -> dict[str, Any]:
    """Return one fence for an owner in the snapshot."""
    return PendingSlotFence(
        fence_id=fence_id,
        original_km_entry_id=km,
        slot=slot,
        rc_entry_id=entry_id,
        owner_ref=_owner_ref(data, identity),
        allocation_ref=f"alloc-{fence_id[:4]}",
        created_transaction_id=OLD_TX,
        created_generation=1,
        fence_type=fence_type,
    ).to_record()


def _tombstone(fence: dict[str, Any], *, kind: str = "association_released") -> dict:
    """Resolve a fence in the target transaction."""
    return resolve_fence_to_tombstone(
        fence,
        tombstone_id="f" + fence["fence_id"][1:],
        resolved_transaction_id=TX,
        resolved_generation=3,
        resolution_kind=kind,
        retained_at=NOW,
    )


def _tuple(mode: AssociationMode, km: str | None, name: str | None, gen: int) -> Any:
    """Return an association tuple."""
    tx = None if gen == 0 else (OLD_TX if gen == 1 else TX)
    return AssociationTuple(gen > 0 or name is not None, name, km, gen, tx, mode)


def _pair(
    prior_registry: AllocationRegistry,
    target_registry: AllocationRegistry,
    old: AssociationTuple,
    new: AssociationTuple,
    *,
    references: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return prior and target snapshots for one appended change of E."""
    prior = _data(
        prior_registry,
        transaction_id=PRIOR_TX,
        generation=2,
        associations={E: old} if old.association_generation else {},
    )
    target = _data(
        target_registry,
        transaction_id=TX,
        generation=3,
        associations={E: new},
    )
    transaction = AssociationTransaction(
        TX, 3, PRIOR_TX, (AssociationChange(E, old, new, references),)
    )
    target["pending_config"] = [transaction.to_record()]
    return prior, target


VERIFIED = AssociationMode.VERIFIED
A = _tuple(VERIFIED, "km_a", "Front Door", 1)
B = _tuple(VERIFIED, "km_b", "Back Door", 2)


def _switch_fixture(
    *, keep_e: bool = False
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """E on lock A (fenced owner, pending clear, alias) switches to B."""
    other = _owner(OTHER, "o1", "km_x", 1, observed=True)
    prior_registry = _registry(
        ("1234", [_owner(E, "e1", "km_a", 1)]),
        ("5678", [_owner(E, "e0:observed:rc_e:km_a:2", "km_a", 2, observed=True)]),
        ("9999", [other]),
    )
    kept: list[tuple[str, list[AllocationOwner]]] = [("9999", [other])]
    if keep_e:
        kept.append(("1234", [_owner(E, "e1", "km_a", 1)]))
    prior, target = _pair(prior_registry, _registry(*kept), A, B)
    fences = [
        _fence(prior, E, "e1", fence_id="1" * 32),
        _fence(prior, E, "e1", fence_id="2" * 32, fence_type="pending_clear"),
        _fence(prior, OTHER, "o1", fence_id="3" * 32, km="km_x"),
    ]
    prior["pending_fences"] = copy.deepcopy(fences)
    target["pending_fences"] = [copy.deepcopy(fences[2])]
    target["tombstones"] = [_tombstone(fences[0]), _tombstone(fences[1])]
    return prior, target, fences


def test_switch_releases_owners_and_tombstones_fences() -> None:
    """A switch drops E's lock records and passes the full validator."""
    prior, target, _fences = _switch_fixture()
    assert lock_link_transition_is_authorized(prior, target, E)
    assert validate_snapshot_transition(prior, target)
    assert not lock_link_transition_is_authorized(prior, target, OTHER)


def test_switch_rejects_any_change_to_other_entries() -> None:
    """Other entries' owners and fences must be byte-identical."""
    prior, target, fences = _switch_fixture()
    changed = copy.deepcopy(target)
    changed["ledger"]["records"][0]["owners"][0]["last_seen"] = (
        "2026-11-22T00:00:00+00:00"
    )
    assert not lock_link_transition_is_authorized(prior, changed, E)

    dropped = copy.deepcopy(target)
    dropped["pending_fences"] = []
    dropped["tombstones"].append(_tombstone(fences[2]))
    assert not lock_link_transition_is_authorized(prior, dropped, E)


def test_switch_rejects_wrong_or_missing_resolution() -> None:
    """Fences must be tombstoned association_released, never clear_confirmed."""
    prior, target, fences = _switch_fixture()
    cleared = copy.deepcopy(target)
    cleared["tombstones"][1] = _tombstone(fences[1], kind="clear_confirmed")
    assert not lock_link_transition_is_authorized(prior, cleared, E)
    assert not validate_snapshot_transition(prior, cleared)

    missing = copy.deepcopy(target)
    missing["tombstones"] = missing["tombstones"][:1]
    assert not lock_link_transition_is_authorized(prior, missing, E)


def test_switch_rejects_owner_left_on_old_lock() -> None:
    """Every lock-bound owner left must carry the target key."""
    prior, target, _fences = _switch_fixture(keep_e=True)
    assert not lock_link_transition_is_authorized(prior, target, E)


def test_switch_rejects_unsupported_target_and_dropped_lockless_owner() -> None:
    """A missing-mode target and the loss of a lockless owner are rejected."""
    lockless = _owner(E, "e-free", None, None)
    prior_registry = _registry(
        ("1111", [lockless]), ("1234", [_owner(E, "e1", "km_a", 1)])
    )
    missing = AssociationTuple(
        True, "Back Door", "km_b", 2, TX, AssociationMode.MISSING
    )
    prior, target = _pair(prior_registry, _registry(), A, missing)
    assert not lock_link_transition_is_authorized(prior, target, E)
    prior, target = _pair(prior_registry, _registry(), A, B)
    assert not lock_link_transition_is_authorized(prior, target, E)
    prior, target = _pair(prior_registry, _registry(("1111", [lockless])), A, B)
    assert lock_link_transition_is_authorized(prior, target, E)


def test_switch_ignores_other_entry_alias_on_a_different_lock() -> None:
    """Releasing E's alias is safe next to another lock's same-slot owner."""
    alias = "e0:observed:rc_e:km_a:4"
    prior_registry = _registry(
        (
            "4321",
            [
                _owner(E, alias, "km_a", 4, observed=True),
                _owner(OTHER, "o-live", "km_x", 4, observed=True),
            ],
        )
    )
    target_registry = _registry(
        ("4321", [_owner(OTHER, "o-live", "km_x", 4, observed=True)])
    )
    prior, target = _pair(prior_registry, target_registry, A, B)
    assert lock_link_transition_is_authorized(prior, target, E)
    assert validate_snapshot_transition(prior, target)


def _confirm_pair(
    target_owners: list[AllocationOwner],
    *,
    prior_owners: list[AllocationOwner] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """E's v4.0.3 records under the legacy slug confirm onto km_k."""
    old = _tuple(AssociationMode.LEGACY_UNRESOLVED, None, "Front Door", 0)
    new = AssociationTuple(True, "Front Door", "km_k", 1, TX, VERIFIED)
    prior_owners = prior_owners or [
        _owner(E, "e1", "front_door", 1),
        _owner(E, "e2:observed:rc_e:front_door:2", "front_door", 2, observed=True),
        _owner(E, "e3", "old_lock", 3),
    ]
    return _pair(
        _registry(*((str(1000 + i), [o]) for i, o in enumerate(prior_owners))),
        _registry(*((str(1000 + i), [o]) for i, o in enumerate(target_owners))),
        old,
        new,
    )


def test_confirm_rekeys_legacy_slug_and_releases_earlier_lock() -> None:
    """Owners under the legacy slug carry K; an earlier lock's owner is released."""
    prior, target = _confirm_pair(
        [
            _owner(E, "e1", "km_k", 1),
            _owner(E, "e2:observed:rc_e:km_k:2", "km_k", 2, observed=True),
        ]
    )
    assert lock_link_transition_is_authorized(prior, target, E)


def test_confirm_rejects_rekey_that_changes_another_field() -> None:
    """A re-key may change only the lock name and identity lock segment."""
    for owner in (
        _owner(E, "e1", "km_k", 9),
        _owner(E, "e1-other", "km_k", 1),
        _owner(E, "e1", "km_k", 1, observed=True),
        _owner(E, "e1", "km_other", 1),
    ):
        prior, target = _confirm_pair([owner])
        assert not lock_link_transition_is_authorized(prior, target, E)


def test_confirm_rejects_existing_or_new_fence() -> None:
    """A confirm cannot re-key when E has a fence, nor create one."""
    rekeyed = [_owner(E, "e1", "km_k", 1)]
    prior, target = _confirm_pair(
        rekeyed, prior_owners=[_owner(E, "e1", "front_door", 1)]
    )
    fence = _fence(prior, E, "e1", fence_id="4" * 32, km="km_k")
    with_fence = copy.deepcopy(prior)
    with_fence["pending_fences"] = [fence]
    tombstoned = copy.deepcopy(target)
    tombstoned["tombstones"] = [_tombstone(fence)]
    assert not lock_link_transition_is_authorized(with_fence, tombstoned, E)

    created = copy.deepcopy(target)
    created["pending_fences"] = [_fence(target, E, "e1", fence_id="5" * 32, km="km_k")]
    assert not lock_link_transition_is_authorized(prior, created, E)


def test_heal_drops_misplaced_records_only() -> None:
    """A heal must find misplaced records and leave no lock-bound owner."""
    same = AssociationTuple(True, "Front Door", "km_k", 1, OLD_TX, VERIFIED)
    healed = AssociationTuple(True, "Front Door", "km_k", 2, TX, VERIFIED)
    misplaced = _registry(("1234", [_owner(E, "e1", "front_door", 1)]))
    prior, target = _pair(misplaced, _registry(), same, healed)
    assert lock_link_transition_is_authorized(prior, target, E)

    keyed = _registry(("1234", [_owner(E, "e1", "km_k", 1)]))
    prior, target = _pair(keyed, _registry(), same, healed)
    assert not lock_link_transition_is_authorized(prior, target, E)

    both = _registry(
        ("1234", [_owner(E, "e1", "front_door", 1)]),
        ("2345", [_owner(E, "e2", "km_k", 2)]),
    )
    prior, target = _pair(
        both, _registry(("2345", [_owner(E, "e2", "km_k", 2)])), same, healed
    )
    assert not lock_link_transition_is_authorized(prior, target, E)


def test_add_lock_releases_leftover_records_and_fences() -> None:
    """A lockless entry with leftover lock records can add a lock."""
    old = AssociationTuple(
        True, None, None, 1, OLD_TX, AssociationMode.EXPLICIT_LOCKLESS
    )
    new = AssociationTuple(True, "Back Door", "km_b", 2, TX, VERIFIED)
    prior, target = _pair(
        _registry(("1234", [_owner(E, "e1", "km_a", 1)])), _registry(), old, new
    )
    fence = _fence(prior, E, "e1", fence_id="6" * 32)
    prior["pending_fences"] = [fence]
    target["tombstones"] = [_tombstone(fence)]
    assert lock_link_transition_is_authorized(prior, target, E)
    assert validate_snapshot_transition(prior, target)


def test_switch_to_lockless_may_carry_an_owner_unchanged() -> None:
    """Only an exact carry onto the same record passes a switch to lockless."""
    lockless = AssociationTuple(
        True, None, None, 2, TX, AssociationMode.EXPLICIT_LOCKLESS
    )
    prior_registry = _registry(("1234", [_owner(E, "e1", "km_a", 1, observed=True)]))
    carried = _owner(E, "e1", None, None)
    prior, target = _pair(prior_registry, _registry(("1234", [carried])), A, lockless)
    assert lock_link_transition_is_authorized(prior, target, E)
    assert validate_snapshot_transition(prior, target)

    prior, target = _pair(prior_registry, _registry(("1234", [carried])), A, B)
    assert not lock_link_transition_is_authorized(prior, target, E)
    for code, owner in (
        ("4321", carried),
        ("1234", _owner(E, "e2", None, None)),
        ("1234", _owner(E, "e1", None, None, observed=True)),
    ):
        prior, target = _pair(prior_registry, _registry((code, [owner])), A, lockless)
        assert not lock_link_transition_is_authorized(prior, target, E)


def test_unfenced_adoption_only_binds_an_observed_lockless_owner() -> None:
    """Only a lockless owner adopted on its own observed record skips a fence."""
    lockless = AssociationTuple(
        True, None, None, 1, OLD_TX, AssociationMode.EXPLICIT_LOCKLESS
    )
    associations = {E: lockless}

    def accepted(prior_owner: AllocationOwner, code: str, target: Any) -> bool:
        """Return whether one owner move passes the ledger rule."""
        prior = _data(
            _registry(("1234", [prior_owner])),
            transaction_id=PRIOR_TX,
            generation=2,
            associations=associations,
        )
        after = _data(
            _registry((code, [target])),
            transaction_id=TX,
            generation=3,
            associations=associations,
        )
        return validate_snapshot_transition(prior, after)

    free = _owner(E, "e1", None, None)
    bound = _owner(E, "e1", "km_a", 1, observed=True)
    assert accepted(free, "1234", bound)
    assert not accepted(free, "1234", _owner(E, "e1", "km_a", 1))
    assert not accepted(free, "4321", bound)
    assert not accepted(_owner(E, "e1", "km_b", 2), "1234", bound)


def test_rekeyed_identity_rewrites_only_lock_segment() -> None:
    """Only observed and forced-release keys on the old lock change."""
    assert rekeyed_identity("x:observed:e:old:1", "old", "km") == "x:observed:e:km:1"
    assert rekeyed_identity("x:reissued:e:old:1", "old", "km") == "x:reissued:e:km:1"
    assert (
        rekeyed_identity("x:observed:e:other:1", "old", "km") == "x:observed:e:other:1"
    )
    assert rekeyed_identity("plain", "old", "km") == "plain"


def test_malformed_history_is_not_authorized() -> None:
    """Unparseable appended history authorizes nothing."""
    prior, target, _fences = _switch_fixture()
    target["pending_config"] = [{"bad": True}]
    assert not lock_link_transition_is_authorized(prior, target, E)
    target["pending_config"] = "bad"
    assert not lock_link_transition_is_authorized(prior, target, E)
    target["pending_config"] = []
    broken = copy.deepcopy(prior)
    broken["ledger"] = None
    assert not lock_link_transition_is_authorized(broken, target, E)
