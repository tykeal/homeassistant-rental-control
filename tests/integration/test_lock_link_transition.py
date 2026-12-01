# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify lock-link transitions against the real protected registry store."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

from homeassistant.config_entries import ConfigEntryDisabler
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control import update_listener
from custom_components.rental_control.allocator import activation
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.association_commit import (
    add_association_transaction_to_envelope,
)
from custom_components.rental_control.allocator.association_references import (
    ledger_owner_reference,
)
from custom_components.rental_control.allocator.association_transactions import (
    AssociationTransaction,
)
from custom_components.rental_control.allocator.associations import AssociationChange
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.lock_link_transition import LockLinkKind
from custom_components.rental_control.allocator.lock_link_transition import (
    LockLinkTarget,
)
from custom_components.rental_control.allocator.lock_link_transition import (
    async_commit_lock_link_transition,
)
from custom_components.rental_control.allocator.lock_link_transition import (
    is_lock_switch,
)
from custom_components.rental_control.allocator.lock_link_transition import (
    lock_link_kind,
)
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import AllocationRecord
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.registry import AllocationRegistry
from custom_components.rental_control.allocator.registry_commit import (
    async_commit_protection_transaction,
)
from custom_components.rental_control.allocator.registry_mutation import (
    _current_exclusion_snapshot,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    PendingSlotFence,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    SnapshotCommitHooks,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    async_commit_registry_snapshot,
)
from custom_components.rental_control.const import CONF_CREATION_DATETIME
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import UNSUB_LISTENERS
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.coordinator_helpers.config_update import (
    AssociationApplyState,
)
from custom_components.rental_control.coordinator_helpers.config_update import (
    project_lock_link,
)
from custom_components.rental_control.coordinator_helpers.config_update import (
    replay_pending_association_transactions,
)
from custom_components.rental_control.keymaster_slot_operations import (
    async_keymaster_slot_operation,
)

SALT = "persisted-code-reference-salt"
BASE_TX = "1" * 32
SEED_TX = "2" * 32
NOW = "2026-11-21T00:00:00+00:00"
E = "rc-e"
OTHER = "rc-o"
VERIFIED = AssociationMode.VERIFIED
LEGACY = AssociationMode.LEGACY_UNRESOLVED
LOCKLESS = AssociationMode.EXPLICIT_LOCKLESS
_LEGACY_FRONT = AssociationTuple(True, "Front Door", None, 0, None, LEGACY)
_COORDINATOR_BASE = {
    "name": "Rental",
    "url": "https://example.com/calendar.ics",
    "timezone": "UTC",
    "checkin": "16:00",
    "checkout": "11:00",
    "start_slot": 10,
    "max_events": 2,
    "days": 90,
    "verify_ssl": True,
    CONF_CREATION_DATETIME: "2026-01-01T00:00:00+00:00",
}
_PENDING_CLEAR = {
    "slot": 10,
    "status": "occupied",
    "missing_count": 3,
    "missing_stay_pending_clear": True,
}


def _verified(km: str, name: str = "Front Door") -> AssociationTuple:
    """Return the tuple the seed transaction commits for a verified entry."""
    return AssociationTuple(True, name, km, 1, SEED_TX, VERIFIED)


def _lockless() -> AssociationTuple:
    """Return the tuple the seed transaction commits for a lockless entry."""
    return AssociationTuple(True, None, None, 1, SEED_TX, LOCKLESS)


def _owner(
    entry_id: str, identity: str, lockname: str | None, slot: int | None
) -> AllocationOwner:
    """Return one adopted owner."""
    return AllocationOwner(
        entry_id=entry_id,
        identity_key=identity,
        origin=AllocationOrigin.ADOPTED,
        lockname=lockname,
        slot=slot,
        first_seen=NOW,
        last_seen=NOW,
    )


def _envelope() -> dict[str, Any]:
    """Return one valid initial protected snapshot."""
    return {
        "version": 2,
        "minor_version": 1,
        "key": "rental_control.code_registry",
        "data": {
            "schema_version": 1,
            "transaction_id": BASE_TX,
            "generation": 1,
            "ledger": {
                "schema_version": 1,
                "updated_at": NOW,
                "code_ref_salt": SALT,
                "records": [],
                "announced_conflicts": {},
            },
            "associations": [],
            "attestations": [],
            "pending_fences": [],
            "holds": [],
            "tombstones": [],
            "pending_config": [],
        },
    }


async def _seed(
    hass: Any,
    tmp_path: Path,
    associations: dict[str, AssociationTuple],
    owners: list[tuple[str, AllocationOwner]],
    *,
    fenced: dict[str, str] | None = None,
) -> tuple[DoorCodeAllocator, ProtectedRegistryStore]:
    """Commit associations, records, and fences to a READY protected store."""
    storage = tmp_path / ".storage"
    storage.mkdir(parents=True, exist_ok=True)
    lock = asyncio.Lock()
    initial = await async_commit_protection_transaction(lock, storage, _envelope())
    assert initial.state is ProtectionLoadState.VALID_V2
    store = ProtectedRegistryStore(hass, lock, storage_dir=storage)
    assert (await store.async_load()).state is ProtectionLoadState.VALID_V2

    for entry_id, association in associations.items():
        data: dict[str, Any] = {"name": entry_id}
        if entry_id == E:
            data[CONF_EXCLUDED_SLOTS] = [{"slot": 9, "reason": "spare"}]
        MockConfigEntry(
            domain=DOMAIN,
            entry_id=entry_id,
            data=association.merge_into_config(data),
        ).add_to_hass(hass)
    changes = tuple(
        AssociationChange(entry_id, _LEGACY_FRONT, association)
        for entry_id, association in associations.items()
        if association.mode is not LEGACY
    )
    if changes:
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
        envelope = add_association_transaction_to_envelope(
            {**_envelope(), "data": loaded.data},
            AssociationTransaction(SEED_TX, 2, BASE_TX, changes),
        )
        assert envelope is not None
        result = await store.async_commit(envelope)
        assert result.state is ProtectionLoadState.VALID_V2

    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = AllocationRegistry(code_ref_salt=SALT)
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}

    def add_records(candidate: AllocationRegistry) -> None:
        """Add every seeded owner as its own record."""
        for code, owner in owners:
            candidate.records[code] = AllocationRecord(
                code=code,
                code_ref=f"ref-{code}",
                encoding_salt_value=owner.entry_id,
                owners=[owner],
                created_at=NOW,
                updated_at=NOW,
            )
        candidate.rebuild_index()

    def add_fences(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Fence the requested owners on their verified Keymaster entry."""
        for index, record in enumerate(data["ledger"]["records"]):
            owner = record["owners"][0]
            km = (fenced or {}).get(owner["identity_key"])
            if km is None:
                continue
            reference = ledger_owner_reference(data, record, owner)
            assert reference is not None
            data["pending_fences"].append(
                PendingSlotFence(
                    fence_id=f"{index + 3:x}" * 32,
                    original_km_entry_id=km,
                    slot=owner["slot"],
                    rc_entry_id=owner["entry_id"],
                    owner_ref=reference,
                    allocation_ref=f"allocation-{index}",
                    created_transaction_id=transaction_id,
                    created_generation=generation,
                    fence_type="allocation",
                ).to_record()
            )

    _generation, exclusions = _current_exclusion_snapshot(hass)
    seeded = await async_commit_registry_snapshot(
        allocator,
        store,
        add_records,
        exclusions,
        lambda: _current_exclusion_snapshot(hass),
        hooks=SnapshotCommitHooks(safety_transition=add_fences),
    )
    assert seeded.state is ProtectionLoadState.VALID_V2
    return allocator, store


def _durable(store: ProtectedRegistryStore) -> dict[str, Any]:
    """Return the acknowledged protected data."""
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    return loaded.data


def _identities(allocator: DoorCodeAllocator) -> dict[str, str | None]:
    """Map every in-memory owner identity to its lock key."""
    return {
        owner.identity_key: owner.lockname
        for record in allocator._registry.records.values()
        for owner in record.owners
    }


async def test_switch_releases_old_lock_without_taking_its_slot_locks(
    hass, tmp_path: Path
) -> None:
    """A switch drops old-lock tracking even while an old slot is busy."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _verified("km-a"), OTHER: _verified("km-a")},
        [
            ("1111", _owner(E, "fenced", "km-a", 3)),
            ("2222", _owner(E, "unfenced", "km-a", 4)),
            ("3333", _owner(E, "forced:reissued:rc-e:km-a:5", "km-a", 5)),
            ("4444", _owner(E, "lockless", None, None)),
            ("5555", _owner(OTHER, "other", "km-a", 6)),
        ],
        fenced={"fenced": "km-a", "other": "km-a"},
    )
    allocator._pending_adoption = {E, OTHER}
    allocator._pending_adoption_slots[E] = frozenset({3})
    old = _verified("km-a")
    target = LockLinkTarget(VERIFIED, "km-b", "Back Door")
    assert lock_link_kind(old, target) is LockLinkKind.SWITCH

    async with async_keymaster_slot_operation(hass, "km-a", 3, wait=False):
        outcome = await async_commit_lock_link_transition(
            allocator, E, old, target, LockLinkKind.SWITCH
        )

    assert outcome.committed and outcome.had_lock_tracking
    assert _identities(allocator) == {"lockless": None, "other": "km-a"}
    data = _durable(store)
    assert [fence["rc_entry_id"] for fence in data["pending_fences"]] == [OTHER]
    released = [item for item in data["tombstones"] if item["rc_entry_id"] == E]
    assert [item["resolution_kind"] for item in released] == ["association_released"]
    assert all(item.get("rc_entry_id") != E for item in data["exclusions"])
    assert allocator._pending_adoption == {E, OTHER}
    assert allocator._readoption_barriers == {E: "km-b"}
    assert E not in allocator._pending_adoption_slots

    assert outcome.transaction is not None
    new = outcome.transaction.changes[0].new
    assert new.verified_keymaster_entry_id == "km-b"
    entry = hass.config_entries.async_get_entry(E)
    assert entry is not None
    assert (
        project_lock_link(hass, E, old, new)
        is AssociationApplyState.CONFIG_WRITE_SCHEDULED
    )
    assert CONF_EXCLUDED_SLOTS not in entry.data
    assert AssociationTuple.from_config(entry.data) == new

    back = await async_commit_lock_link_transition(
        allocator,
        E,
        new,
        LockLinkTarget(VERIFIED, "km-a", "Front Door"),
        LockLinkKind.SWITCH,
    )
    assert back.committed and not back.had_lock_tracking
    assert _identities(allocator) == {"lockless": None, "other": "km-a"}


async def test_confirm_rekeys_legacy_slug_and_attests_new_references(
    hass, tmp_path: Path
) -> None:
    """A confirm keeps the slug's records under K and releases older locks."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _LEGACY_FRONT},
        [
            ("1111", _owner(E, "booking", "front_door", 3)),
            ("2222", _owner(E, "seen:observed:rc-e:front_door:4", "front_door", 4)),
            ("3333", _owner(E, "earlier", "old_lock", 5)),
        ],
    )
    target = LockLinkTarget(VERIFIED, "km-k", "Front Door")
    assert lock_link_kind(_LEGACY_FRONT, target) is LockLinkKind.CONFIRM

    outcome = await async_commit_lock_link_transition(
        allocator, E, _LEGACY_FRONT, target, LockLinkKind.CONFIRM
    )

    assert outcome.committed and outcome.had_lock_tracking
    assert _identities(allocator) == {
        "booking": "km-k",
        "seen:observed:rc-e:km-k:4": "km-k",
    }
    data = _durable(store)
    assert len(data["attestations"]) == 1
    assert data["attestations"][0]["selected_keymaster_entry_id"] == "km-k"
    assert outcome.transaction is not None
    assert outcome.transaction.changes[0].affected_references


async def test_heal_and_add_lock_release_lock_bound_records(
    hass, tmp_path: Path
) -> None:
    """Heal drops every lock-bound record; adding a lock drops leftovers."""
    allocator, _store = await _seed(
        hass,
        tmp_path,
        {E: _verified("km-k"), OTHER: _lockless()},
        [
            ("1111", _owner(E, "misplaced", "front_door", 3)),
            ("2222", _owner(E, "keyed", "km-k", 4)),
            ("3333", _owner(OTHER, "leftover", "km-a", 5)),
            ("4444", _owner(OTHER, "kept", None, None)),
        ],
    )
    old = _verified("km-k")
    heal_target = LockLinkTarget(VERIFIED, "km-k", "Front Door")
    assert lock_link_kind(old, heal_target) is LockLinkKind.HEAL
    healed = await async_commit_lock_link_transition(
        allocator, E, old, heal_target, LockLinkKind.HEAL
    )
    assert healed.committed
    assert _identities(allocator) == {"leftover": "km-a", "kept": None}

    add_target = LockLinkTarget(VERIFIED, "km-b", "Back Door")
    assert lock_link_kind(_lockless(), add_target) is LockLinkKind.ADD_LOCK
    added = await async_commit_lock_link_transition(
        allocator, OTHER, _lockless(), add_target, LockLinkKind.ADD_LOCK
    )
    assert added.committed and added.had_lock_tracking
    assert _identities(allocator) == {"kept": None}


def _other_wants(code: str, identity: str) -> AllocationRequest:
    """Ask for a code on behalf of the lockless entry."""
    return AllocationRequest(
        entry_id=OTHER, identity_key=identity, preferred_code=code, code_length=4
    )


async def _restart(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> DoorCodeAllocator:
    """Start a fresh protected allocator from the acknowledged snapshot."""

    def store_factory(hass_: Any, lock: asyncio.Lock) -> ProtectedRegistryStore:
        """Bind the restarted store to the seeded storage directory."""
        return ProtectedRegistryStore(hass_, lock, storage_dir=tmp_path / ".storage")

    monkeypatch.setattr(activation, "ProtectedRegistryStore", store_factory)
    restarted = DoorCodeAllocator(hass)
    restarted._protection_required = True
    await restarted.async_load()
    loaded = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE].loaded_result
    assert loaded is not None and loaded.state is ProtectionLoadState.VALID_V2
    return restarted


async def _read_lock(
    allocator: DoorCodeAllocator,
    monkeypatch: pytest.MonkeyPatch,
    lockname: str,
    observed: dict[str, int],
) -> None:
    """Run one complete protected cycle that reads and adopts ``observed``."""
    monkeypatch.setattr(
        "custom_components.rental_control.allocator.issuance.observation_preflight",
        lambda *_args: None,
    )
    adoptions = [
        AdoptionRequest(
            entry_id=E,
            identity_key=f"guest-{code}",
            code=code,
            code_length=4,
            lockname=lockname,
            slot=slot,
        )
        for code, slot in observed.items()
    ]
    await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id=E,
                lockname=lockname,
                managed_slots=frozenset({3, 4}),
                observed_codes=observed,
                unreadable_slots=frozenset(),
            ),
            adoptions=adoptions,
            rekeys=[],
            allocations=[],
            active_keys={item.identity_key for item in adoptions},
        )
    )


async def test_heal_barrier_survives_unload_restart_and_disable(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A healed lock's released codes cannot be issued before it is re-read."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _verified("km-k"), OTHER: _lockless()},
        [("1234", _owner(E, "misplaced", "front_door", 3))],
    )
    target = LockLinkTarget(VERIFIED, "km-k", "Front Door")
    healed = await async_commit_lock_link_transition(
        allocator, E, _verified("km-k"), target, LockLinkKind.HEAL
    )
    assert healed.committed
    assert "1234" not in allocator._registry.records
    assert _durable(store)["adoption_barriers"] == [
        {"rc_entry_id": E, "lock_key": "km-k"}
    ]
    withheld = await allocator.async_allocate(_other_wants("1234", "during-heal"))
    assert withheld.code is None and withheld.reason == "adoption_pending"

    # Disabling unloads the entry, and a restart skips disabled entries.
    await allocator.async_unregister_entry(E)
    entry = hass.config_entries.async_get_entry(E)
    object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
    restarted = await _restart(hass, tmp_path, monkeypatch)
    assert restarted._readoption_barriers == {E: "km-k"}
    withheld = await restarted.async_allocate(_other_wants("1234", "after-restart"))
    assert withheld.code is None and withheld.reason == "adoption_pending"

    # Enabling reloads the entry; a read of another lock lifts nothing.
    object.__setattr__(entry, "disabled_by", None)
    restarted = await _restart(hass, tmp_path, monkeypatch)
    await restarted.async_register_entry(E)
    await _read_lock(restarted, monkeypatch, "km-other", {})
    assert restarted._readoption_barriers == {E: "km-k"}

    await _read_lock(restarted, monkeypatch, "km-k", {"1234": 3})
    assert E not in restarted._pending_adoption
    assert restarted._readoption_barriers == {}
    issued = await restarted.async_allocate(_other_wants("1234", "after-read"))
    assert issued.code is not None and issued.code != "1234"

    restarted = await _restart(hass, tmp_path, monkeypatch)
    assert restarted._readoption_barriers == {}
    assert (
        _durable(hass.data[DOMAIN][PROTECTED_REGISTRY_STORE])["adoption_barriers"] == []
    )


@pytest.mark.parametrize(
    ("old", "kind"),
    [
        (_verified("km-a"), LockLinkKind.SWITCH),
        (_lockless(), LockLinkKind.ADD_LOCK),
        (_LEGACY_FRONT, LockLinkKind.LINK),
    ],
)
async def test_new_target_lock_stays_gated_until_it_is_read(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old: AssociationTuple,
    kind: LockLinkKind,
) -> None:
    """A code already on the new lock is never issued before that lock is read."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: old, OTHER: _lockless()},
        [("5555", _owner(E, "old-lock", "km-a", 4))]
        if kind is LockLinkKind.SWITCH
        else [],
    )
    target = LockLinkTarget(VERIFIED, "km-b", "Front Door")
    assert lock_link_kind(old, target) is (
        LockLinkKind.CONFIRM if kind is LockLinkKind.LINK else kind
    )
    moved = await async_commit_lock_link_transition(allocator, E, old, target, kind)
    assert moved.committed
    assert _identities(allocator) == {}
    assert _durable(store)["adoption_barriers"] == [
        {"rc_entry_id": E, "lock_key": "km-b"}
    ]
    withheld = await allocator.async_allocate(_other_wants("1234", "after-commit"))
    assert withheld.code is None and withheld.reason == "adoption_pending"

    # The change reloads the entry: neither the unload nor a restart opens it.
    await allocator.async_unregister_entry(E)
    withheld = await allocator.async_allocate(_other_wants("1234", "during-reload"))
    assert withheld.code is None and withheld.reason == "adoption_pending"
    restarted = await _restart(hass, tmp_path, monkeypatch)
    withheld = await restarted.async_allocate(_other_wants("1234", "after-restart"))
    assert withheld.code is None and withheld.reason == "adoption_pending"

    await restarted.async_register_entry(E)
    await _read_lock(restarted, monkeypatch, "km-b", {"1234": 3})
    assert restarted._readoption_barriers == {}
    issued = await restarted.async_allocate(_other_wants("1234", "after-read"))
    assert issued.code is not None and issued.code != "1234"


async def test_switch_to_lockless_drops_the_barrier(hass, tmp_path: Path) -> None:
    """Leaving a lock replaces the barrier the earlier change recorded."""
    allocator, store = await _seed(hass, tmp_path, {E: _lockless()}, [])
    target = LockLinkTarget(VERIFIED, "km-b", "Front Door")
    added = await async_commit_lock_link_transition(
        allocator, E, _lockless(), target, LockLinkKind.ADD_LOCK
    )
    assert added.committed and allocator._readoption_barriers == {E: "km-b"}
    assert added.transaction is not None
    dropped = await async_commit_lock_link_transition(
        allocator,
        E,
        added.transaction.changes[0].new,
        LockLinkTarget(LOCKLESS, None, None),
        LockLinkKind.SWITCH,
    )
    assert dropped.committed
    assert allocator._readoption_barriers == {}
    assert E not in allocator._pending_adoption
    assert _durable(store)["adoption_barriers"] == []


@pytest.mark.parametrize(
    ("target", "cache_lock", "kept"),
    [
        (LockLinkTarget(VERIFIED, "km-k", "Front Door"), "Front Door", True),
        (LockLinkTarget(VERIFIED, "km-k", "Front Door"), "Back Door", False),
        (LockLinkTarget(VERIFIED, "km-b", "Back Door"), "Front Door", False),
    ],
)
async def test_unloaded_confirm_keeps_the_pending_clear(
    hass,
    tmp_path: Path,
    target: LockLinkTarget,
    cache_lock: str,
    kept: bool,
) -> None:
    """A confirm made while the entry is unloaded keeps its slot cache."""
    allocator, _store = await _seed(hass, tmp_path, {E: _LEGACY_FRONT}, [])
    entry = hass.config_entries.async_get_entry(E)
    base = _COORDINATOR_BASE
    cached = AssociationTuple(True, cache_lock, None, 0, None, LEGACY)
    hass.config_entries.async_update_entry(entry, data=cached.merge_into_config(base))
    coordinator = RentalControlCoordinator(hass, entry)
    await coordinator.async_load_slot_store()
    coordinator._slot_mappings["mappings"]["cancelled"] = _PENDING_CLEAR
    await coordinator._async_save_slot_store_impl()

    kind = lock_link_kind(_LEGACY_FRONT, target)
    outcome = await async_commit_lock_link_transition(
        allocator, E, _LEGACY_FRONT, target, kind
    )
    assert outcome.committed and outcome.transaction is not None
    new = outcome.transaction.changes[0].new
    hass.config_entries.async_update_entry(entry, data=new.merge_into_config(base))

    reloaded = RentalControlCoordinator(hass, entry)
    assert reloaded.lock_key == target.keymaster_entry_id
    await reloaded.async_load_slot_store()
    mapping = reloaded._slot_mappings["mappings"].get("cancelled")
    if not kept:
        assert mapping is None
        return
    assert mapping is not None
    assert mapping["missing_count"] == 3
    assert mapping["missing_stay_pending_clear"] is True
    await reloaded._async_save_slot_store_impl()
    assert reloaded._store is not None
    raw = await reloaded._store.async_load()
    assert raw is not None and raw["lock_key"] == "km-k"


async def test_confirm_keeps_the_slot_cache_when_rekeying_fails(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed rekey of a same-lock cache never removes it."""
    allocator, _store = await _seed(hass, tmp_path, {E: _LEGACY_FRONT}, [])
    entry = hass.config_entries.async_get_entry(E)
    hass.config_entries.async_update_entry(
        entry, data=_LEGACY_FRONT.merge_into_config(_COORDINATOR_BASE)
    )
    coordinator = RentalControlCoordinator(hass, entry)
    await coordinator.async_load_slot_store()
    coordinator._slot_mappings["mappings"]["cancelled"] = _PENDING_CLEAR
    await coordinator._async_save_slot_store_impl()

    target = LockLinkTarget(VERIFIED, "km-k", "Front Door")
    outcome = await async_commit_lock_link_transition(
        allocator, E, _LEGACY_FRONT, target, LockLinkKind.CONFIRM
    )
    assert outcome.committed and outcome.transaction is not None
    new = outcome.transaction.changes[0].new
    hass.config_entries.async_update_entry(
        entry, data=new.merge_into_config(_COORDINATOR_BASE)
    )
    store = coordinator._store
    assert store is not None
    monkeypatch.setattr(store, "async_save", AsyncMock(side_effect=OSError("disk")))
    remove = AsyncMock()
    monkeypatch.setattr(store, "async_remove", remove)
    hass.data[DOMAIN][E] = {COORDINATOR: coordinator, UNSUB_LISTENERS: []}
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", MagicMock())

    await update_listener(hass, entry)

    remove.assert_not_awaited()
    reloaded = RentalControlCoordinator(hass, entry)
    await reloaded.async_load_slot_store()
    kept = reloaded._slot_mappings["mappings"]["cancelled"]
    assert {key: kept[key] for key in _PENDING_CLEAR} == _PENDING_CLEAR


async def test_unavailable_store_or_fenced_confirm_changes_nothing(
    hass, tmp_path: Path
) -> None:
    """Refused commits leave records and adoption state untouched."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _verified("km-a")},
        [("1111", _owner(E, "fenced", "km-a", 3))],
        fenced={"fenced": "km-a"},
    )
    allocator._pending_adoption = {E}
    before = copy.deepcopy(_durable(store))
    target = LockLinkTarget(VERIFIED, "km-a", "Front Door")

    refused = await async_commit_lock_link_transition(
        allocator, E, _verified("km-a"), target, LockLinkKind.LINK
    )
    assert not refused.committed
    assert refused.result.failure_code == "association_unavailable", refused

    hass.data[DOMAIN] = {}
    missing = await async_commit_lock_link_transition(
        allocator,
        E,
        _verified("km-a"),
        LockLinkTarget(VERIFIED, "km-b", "Back Door"),
        LockLinkKind.SWITCH,
    )
    assert not missing.committed
    assert _durable(store) == before
    assert allocator._pending_adoption == {E}
    assert _identities(allocator) == {"fenced": "km-a"}


async def test_replay_drops_exclusions_only_for_a_switch(hass) -> None:
    """A replayed switch clears stale exclusions; a confirm keeps them."""
    exclusions = [{"slot": 9, "reason": "spare"}]
    old = _verified("km-a")
    for entry_id, new in (
        ("rc-switch", AssociationTuple(True, "Back", "km-b", 2, "3" * 32, VERIFIED)),
        ("rc-same", AssociationTuple(True, "Front", "km-a", 2, "3" * 32, VERIFIED)),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            entry_id=entry_id,
            data=old.merge_into_config({CONF_EXCLUDED_SLOTS: exclusions}),
        )
        entry.add_to_hass(hass)
        transaction = AssociationTransaction(
            "3" * 32, 5, "4" * 32, (AssociationChange(entry_id, old, new),)
        )
        assert (
            replay_pending_association_transactions(hass, (transaction,))
            is AssociationApplyState.CONFIG_WRITE_SCHEDULED
        )
        assert AssociationTuple.from_config(entry.data) == new
        assert (CONF_EXCLUDED_SLOTS in entry.data) is (entry_id == "rc-same")


@pytest.mark.parametrize(
    ("old", "new", "switch"),
    [
        (_verified("km-a"), _verified("km-b"), True),
        (_verified("km-a"), _verified("km-a", "Renamed"), False),
        (_verified("km-a"), _lockless(), True),
        (_lockless(), _verified("km-a"), False),
        (_LEGACY_FRONT, _verified("km-a", "front door"), False),
        (_LEGACY_FRONT, _verified("km-a", "Back Door"), True),
        (AssociationTuple(True, None, None, 0, None, LEGACY), _lockless(), False),
    ],
)
def test_is_lock_switch_reads_tuples_only(
    old: AssociationTuple, new: AssociationTuple, switch: bool
) -> None:
    """Switch detection compares lock identity, not display names."""
    assert is_lock_switch(old, new) is switch


async def test_project_lock_link_guards_missing_changed_and_failed_entries(
    hass,
) -> None:
    """Projection writes only the exact predecessor tuple it was given."""
    old = _verified("km-a")
    new = AssociationTuple(True, "Back", "km-b", 2, "3" * 32, VERIFIED)
    assert (
        project_lock_link(hass, "rc-missing", old, new)
        is AssociationApplyState.CONFIG_REPLAY_REQUIRED
    )
    entry = MockConfigEntry(domain=DOMAIN, entry_id=E, data=old.merge_into_config({}))
    entry.add_to_hass(hass)
    assert project_lock_link(hass, E, new, new) is AssociationApplyState.CONFIG_CHANGED

    def fail(_entry: Any, **_kwargs: Any) -> None:
        """Model a config update failure."""
        raise OSError("boom")

    assert (
        project_lock_link(hass, E, old, new, entry_updater=fail)
        is AssociationApplyState.CONFIG_REPLAY_REQUIRED
    )
    assert AssociationTuple.from_config(entry.data) == old
