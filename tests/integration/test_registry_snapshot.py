# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify staged allocator snapshots commit before publication."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import copy
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control.allocator import adoption
from custom_components.rental_control.allocator import issuance
from custom_components.rental_control.allocator import registry_commit
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.association_commit import (
    add_association_transaction_to_envelope,
)
from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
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
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import AllocationRecord
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadResult
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.registry import AllocationRegistry
from custom_components.rental_control.allocator.registry_commit import (
    async_commit_protection_transaction,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    PendingSlotFence,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    resolve_fence_to_tombstone,
)
from custom_components.rental_control.allocator.registry_safety_transitions import (
    authorize_snapshot_owner_transition,
)
from custom_components.rental_control.allocator.registry_safety_transitions import (
    snapshot_requires_owner_authorization,
)
from custom_components.rental_control.allocator.registry_safety_transitions import (
    validate_snapshot_transition,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    SnapshotCommitHooks,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    async_commit_registry_snapshot,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    serialize_exclusion_snapshots,
)
from custom_components.rental_control.allocator.registry_snapshot_owner_transitions import (
    OwnerTransitionLock,
)
from custom_components.rental_control.allocator.registry_snapshot_owner_transitions import (
    owner_transition_slots,
)
from custom_components.rental_control.allocator.registry_validation import (
    prepare_exact_json_bytes,
)
from custom_components.rental_control.allocator.release_guard import (
    release_guard_reason,
)
from custom_components.rental_control.allocator.store import code_ref_for
from custom_components.rental_control.allocator.store import serialize_registry_ledger
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import STORE_CODE_REGISTRY_KEY
from custom_components.rental_control.coordinator_helpers import slot_notifications
from custom_components.rental_control.coordinator_helpers.diagnostics import (
    _protection_status_diagnostics,
)
from custom_components.rental_control.keymaster_slot_operations import (
    async_keymaster_slot_operation,
)

_BASE_TX = "a" * 32


def _empty_envelope() -> dict[str, object]:
    """Return one valid initial protected snapshot."""
    return {
        "version": 2,
        "minor_version": 1,
        "key": "rental_control.code_registry",
        "data": {
            "schema_version": 1,
            "transaction_id": _BASE_TX,
            "generation": 1,
            "ledger": {
                "schema_version": 1,
                "updated_at": "2026-11-21T00:00:00+00:00",
                "code_ref_salt": "persisted-code-reference-salt",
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


def _owner(
    entry_id: str,
    identity: str,
    *,
    slot: int,
) -> AllocationOwner:
    """Return one non-sensitive test owner."""
    return AllocationOwner(
        entry_id=entry_id,
        identity_key=identity,
        origin=AllocationOrigin.ADOPTED,
        lockname=f"lock.{entry_id}",
        slot=slot,
        lock_observed=True,
        first_seen="2026-11-21T00:00:00+00:00",
        last_seen="2026-11-21T00:00:00+00:00",
    )


def _snapshot_provider(exclusions: list[dict[str, Any]], generation: int = 1):
    """Return a live-snapshot source for the protected commit seam."""
    snapshot = copy.deepcopy(exclusions)

    def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
        """Return a copy as an event-loop config snapshot would."""
        return generation, copy.deepcopy(snapshot)

    return current_snapshot


def test_exclusion_snapshot_serializer_requires_unique_bounded_slot_records() -> None:
    """Every selected entry contributes one canonical, sorted exclusion snapshot."""
    entries = [
        SimpleNamespace(
            entry_id="rc-b",
            data={
                CONF_EXCLUDED_SLOTS: [
                    {"slot": 12},
                    {"slot": 10, "reason": "hold"},
                ]
            },
        ),
        SimpleNamespace(
            entry_id="rc-a",
            data={CONF_EXCLUDED_SLOTS: [{"slot": 3, "reason": None}]},
        ),
        SimpleNamespace(entry_id="rc-empty", data={CONF_EXCLUDED_SLOTS: []}),
    ]
    assert serialize_exclusion_snapshots(entries) == [
        {"rc_entry_id": "rc-a", "slots": [{"slot": 3, "reason": None}]},
        {
            "rc_entry_id": "rc-b",
            "slots": [
                {"slot": 10, "reason": "hold"},
                {"slot": 12, "reason": None},
            ],
        },
    ]

    malformed_entries = (
        [SimpleNamespace(entry_id="", data={})],
        [SimpleNamespace(entry_id="rc", data=None)],
        [SimpleNamespace(entry_id="rc", data={CONF_EXCLUDED_SLOTS: None})],
        [
            SimpleNamespace(entry_id="rc", data={}),
            SimpleNamespace(entry_id="rc", data={}),
        ],
        [
            SimpleNamespace(
                entry_id="rc",
                data={CONF_EXCLUDED_SLOTS: [{"slot": True}]},
            )
        ],
        [
            SimpleNamespace(
                entry_id="rc",
                data={CONF_EXCLUDED_SLOTS: [{"slot": 1}, {"slot": 1}]},
            )
        ],
        [
            SimpleNamespace(
                entry_id="rc",
                data={CONF_EXCLUDED_SLOTS: [{"slot": 1, "reason": 2}]},
            )
        ],
        [
            SimpleNamespace(
                entry_id="rc",
                data={CONF_EXCLUDED_SLOTS: [{"slot": 1, "unknown": "ignored"}]},
            )
        ],
    )
    for malformed in malformed_entries:
        with pytest.raises(ValueError):
            serialize_exclusion_snapshots(malformed)


async def _ready_store(
    hass, storage: Path
) -> tuple[ProtectedRegistryStore, asyncio.Lock]:
    """Create an acknowledged v2 baseline and its READY store."""
    storage.mkdir(parents=True, exist_ok=True)
    lock = asyncio.Lock()
    initial = await async_commit_protection_transaction(
        lock,
        storage,
        _empty_envelope(),
    )
    assert initial.state is ProtectionLoadState.VALID_V2
    store = ProtectedRegistryStore(hass, lock, storage_dir=storage)
    loaded = await store.async_load()
    assert loaded.state is ProtectionLoadState.VALID_V2
    return store, lock


def _notice_cycle(entry_id: str, *, complete: bool, code: str = "4831") -> CycleRequest:
    """Build one synthetic physical-slot read for the protected cycle path."""
    return CycleRequest(
        observation=CycleObservation(
            entry_id=entry_id,
            lockname="front",
            managed_slots=frozenset({1}),
            observed_codes={code: 1} if complete else {},
            unreadable_slots=frozenset() if complete else frozenset({1}),
        ),
        adoptions=[
            AdoptionRequest(
                entry_id=entry_id,
                identity_key=entry_id,
                code=code,
                code_length=4,
                lockname="front",
                slot=1,
            )
        ]
        if complete
        else [],
        rekeys=[],
        allocations=[],
        active_keys={entry_id},
        adoption_complete=complete,
    )


async def _notice_allocator(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DoorCodeAllocator, dict[str, str]]:
    """Use real protected storage, isolating only physical identity authorization."""
    store, lock = await _ready_store(hass, tmp_path / ".storage")
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator._protection_required = True
    allocator._pending_adoption = {"rc-a", "rc-b"}
    allocator._gate_deadline = 1.0
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}
    live: dict[str, str] = {}

    def create(_hass, message: str, **kwargs: Any) -> None:
        """Observe notices only while the real store has a ready committed state."""
        assert store.operation_snapshot_ready()
        live[kwargs["notification_id"]] = message

    def dismiss(_hass, notification_id: str) -> None:
        """Observe dismissals only after protected commit acknowledgement."""
        assert store.operation_snapshot_ready()
        live.pop(notification_id, None)

    monkeypatch.setattr(
        "custom_components.rental_control.allocator.allocator.async_create", create
    )
    monkeypatch.setattr(slot_notifications, "async_dismiss", dismiss)
    monkeypatch.setattr(issuance, "observation_preflight", lambda *_args: None)
    return allocator, live


async def test_adoption_notice_tracks_committed_progress_and_recurrence(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout, partial adoption, completion and readoption reconcile durably."""
    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    notice_id = f"{DOMAIN}_code_registry_adoption_pending"
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    assert "in 2 entries" in live[notice_id]
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=True))
    assert allocator._pending_adoption == {"rc-b"}
    assert "in 1 entries" in live[notice_id]
    await allocator.async_resolve_cycle(
        _notice_cycle("rc-b", complete=True, code="5927")
    )
    assert allocator._pending_adoption == set()
    assert notice_id not in live

    await allocator.async_register_entry("rc-a")
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    assert notice_id not in live
    allocator._gate_deadline = 1.0
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    assert "in 1 entries" in live[notice_id]
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=True))
    assert notice_id not in live


@pytest.mark.parametrize("final", [False, True])
async def test_failed_adoption_commit_keeps_notice_and_pending_entries(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final: bool
) -> None:
    """Neither progress nor completion is published on rejected marker writes."""
    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    if final:
        allocator._pending_adoption = {"rc-a"}
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    before = dict(live)
    pending = set(allocator._pending_adoption)
    monkeypatch.setattr(registry_commit, "_atomic_write_acknowledged", lambda *_: False)
    result = await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=True))
    assert result.blocked_reason == "protective_unknown"
    assert live == before
    assert allocator._pending_adoption == pending
    assert not allocator._adopted_locks


async def test_same_transaction_warning_cannot_resurrect_completed_notice(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued timeout uses the final committed gate even if it completes later."""
    from custom_components.rental_control.allocator import issuance_observation
    from custom_components.rental_control.allocator.registry_mutation import (
        async_commit_staged_registry,
    )
    from custom_components.rental_control.allocator.registry_mutation import (
        clone_allocator,
    )

    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    allocator._pending_adoption = {"rc-a"}
    baseline = copy.deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    staged._warn_if_gate_expired()
    assert not live
    issuance_observation.record_adoption(
        staged, _notice_cycle("rc-a", complete=True), unaccounted=frozenset()
    )
    committed = await async_commit_staged_registry(allocator, baseline, staged)
    assert committed.state is ProtectionLoadState.VALID_V2
    assert not live


async def test_restart_stale_notice_clears_after_committed_adoption(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A notice from an earlier process clears even before the new timeout."""
    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    allocator._pending_adoption = {"rc-a"}
    allocator._gate_deadline = 1e20
    notice_id = f"{DOMAIN}_code_registry_adoption_pending"
    live[notice_id] = "earlier process"
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=True))
    assert not live


async def test_adoption_notice_reconciles_unload_barriers_and_removal(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unload keeps a readoption barrier; permanent removal drops its notice."""
    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    notice_id = f"{DOMAIN}_code_registry_adoption_pending"
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    await allocator.async_unregister_entry("rc-b")
    assert "in 1 entries" in live[notice_id]
    allocator._readoption_barriers["rc-a"] = "front"
    await allocator.async_unregister_entry("rc-a")
    assert allocator._pending_adoption == {"rc-a"}
    assert notice_id in live
    await allocator.async_mark_entry_removed("rc-a")
    assert not allocator._pending_adoption
    assert notice_id not in live
    await allocator.async_register_entry("rc-a")
    assert not allocator._gate_warning_sent
    assert notice_id not in live


async def test_failed_commit_does_not_publish_initial_timeout_notice(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected registry update also discards its first queued timeout notice."""
    from dataclasses import replace

    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    request = _notice_cycle("rc-a", complete=True)
    request = replace(
        request,
        observation=replace(
            request.observation,
            managed_slots=frozenset({1, 2}),
            unreadable_slots=frozenset({2}),
        ),
        adoption_complete=False,
    )
    monkeypatch.setattr(registry_commit, "_atomic_write_acknowledged", lambda *_: False)
    result = await allocator.async_resolve_cycle(request)
    assert result.blocked_reason == "protective_unknown"
    assert not live
    assert not allocator._gate_warning_sent
    assert allocator._pending_adoption == {"rc-a", "rc-b"}


@pytest.mark.parametrize("acknowledge", [False, True])
async def test_cancelled_adoption_reconciles_only_acknowledged_storage(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acknowledge: bool
) -> None:
    """Cancellation still publishes notices for drained, acknowledged commits."""
    allocator, live = await _notice_allocator(hass, tmp_path, monkeypatch)
    allocator._pending_adoption = {"rc-a"}
    await allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=False))
    before = dict(live)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write = registry_commit._atomic_write_acknowledged

    def delayed_write(path: Path, data: bytes, maximum: int) -> bool:
        """Pause submitted real storage I/O until cancellation is pending."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10)
        return write(path, data, maximum) if acknowledge else False

    monkeypatch.setattr(registry_commit, "_atomic_write_acknowledged", delayed_write)
    task = asyncio.create_task(
        allocator.async_resolve_cycle(_notice_cycle("rc-a", complete=True))
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert live == before
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if acknowledge:
        assert not live
        assert not allocator._pending_adoption
        assert allocator._registry.code_for_identity("rc-a") == "4831"
    else:
        assert live == before
        assert allocator._pending_adoption == {"rc-a"}


async def test_protected_alias_migration_uses_actual_adoption_path(
    hass,
    tmp_path: Path,
) -> None:
    """Same verified lock aliases migrate only with an acknowledged snapshot."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    old_association = AssociationTuple(
        True, "lock.front_door", None, 0, None, AssociationMode.LEGACY_UNRESOLVED
    )
    transaction_id = "2" * 32
    source_association = AssociationTuple(
        True,
        "lock.front_door",
        "km-shared",
        1,
        transaction_id,
        AssociationMode.VERIFIED,
    )
    association_transaction = AssociationTransaction(
        transaction_id,
        2,
        _BASE_TX,
        (
            AssociationChange("rc-a", old_association, source_association),
            AssociationChange("rc-b", old_association, source_association),
        ),
    )
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    envelope = add_association_transaction_to_envelope(
        {
            "version": 2,
            "minor_version": 1,
            "key": "rental_control.code_registry",
            "data": loaded.data,
        },
        association_transaction,
    )
    assert envelope is not None
    association_result = await store.async_commit(envelope)
    assert association_result.state is ProtectionLoadState.VALID_V2

    source_request = AdoptionRequest(
        entry_id="rc-a",
        identity_key="source-booking",
        code="4729",
        code_length=4,
        lockname="lock.front_door",
        slot=10,
    )
    alias_key = issuance.observed_alias_key(source_request)

    def stage_observed_alias(candidate: AllocationRegistry) -> None:
        """Create the alias through the actual suppressed-slot routine."""
        staged_allocator = copy.copy(allocator)
        staged_allocator._registry = candidate
        adoption.reserve_observed_code(staged_allocator, source_request)
        candidate.records["6813"] = AllocationRecord(
            code="6813",
            code_ref="unrelated-code-ref",
            encoding_salt_value="rc-c",
            owners=[_owner("rc-c", "later-owner", slot=11)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )
        candidate.rebuild_index()

    def add_alias_fence(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Bind the alias to the exact acknowledged source allocation."""
        ledger = data["ledger"]
        assert isinstance(ledger, dict)
        record = ledger["records"][0]
        owner = record["owners"][0]
        owner_ref = ledger_owner_reference(data, record, owner)
        assert owner_ref is not None
        data["pending_fences"].append(
            PendingSlotFence(
                fence_id="3" * 32,
                original_km_entry_id="km-shared",
                slot=10,
                rc_entry_id="rc-a",
                owner_ref=owner_ref,
                allocation_ref="source-allocation",
                created_transaction_id=transaction_id,
                created_generation=generation,
                fence_type="allocation",
            ).to_record()
        )

    first = await async_commit_registry_snapshot(
        allocator,
        store,
        stage_observed_alias,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(safety_transition=add_alias_fence),
    )
    assert first.state is ProtectionLoadState.VALID_V2
    prior = store.loaded_result
    assert prior is not None and prior.data is not None
    prior_fence = prior.data["pending_fences"][0]

    target_request = AdoptionRequest(
        entry_id="rc-b",
        identity_key="target-booking",
        code="4729",
        code_length=4,
        lockname="lock.front_door",
        slot=10,
    )
    associations = {"rc-a": source_association, "rc-b": source_association}

    def stage_alias_transfer(candidate: AllocationRegistry) -> None:
        """Replace only the proven alias through actual adoption behavior."""
        staged_allocator = copy.copy(allocator)
        staged_allocator._registry = candidate
        result = staged_allocator._adopt_associated_alias_unlocked(
            target_request, associations
        )
        assert result.code == "4729"
        assert alias_key not in candidate.by_identity
        assert candidate.code_for_identity("target-booking") == "4729"

    def record_alias_transfer(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Resolve the old source fence and fence the new real owner."""
        data["pending_fences"] = []
        data["tombstones"].append(
            resolve_fence_to_tombstone(
                prior_fence,
                tombstone_id="4" * 32,
                resolved_transaction_id=transaction_id,
                resolved_generation=generation,
                resolution_kind="owner_released",
                retained_at="2026-11-21T00:01:00+00:00",
            )
        )
        ledger = data["ledger"]
        assert isinstance(ledger, dict)
        record = ledger["records"][0]
        owner = next(
            item
            for item in record["owners"]
            if item["identity_key"] == "target-booking"
        )
        owner_ref = ledger_owner_reference(data, record, owner)
        assert owner_ref is not None
        data["pending_fences"].append(
            PendingSlotFence(
                fence_id="5" * 32,
                original_km_entry_id="km-shared",
                slot=10,
                rc_entry_id="rc-b",
                owner_ref=owner_ref,
                allocation_ref="target-allocation",
                created_transaction_id=transaction_id,
                created_generation=generation,
                fence_type="allocation",
            ).to_record()
        )

    def authorize_observed_adoption(
        before: AllocationRegistry,
        after: AllocationRegistry,
    ) -> bool:
        """Use actual adoption state and refuse to release a programmed slot."""
        old_record = before.records.get("4729")
        old_alias = (
            next(
                (
                    owner
                    for owner in old_record.owners
                    if owner.identity_key == alias_key
                ),
                None,
            )
            if old_record is not None
            else None
        )
        observation = CycleObservation(
            entry_id="rc-a",
            lockname="lock.front_door",
            managed_slots=frozenset({10}),
            observed_codes={"4729": 10},
            unreadable_slots=frozenset(),
        )
        return bool(
            old_record is not None
            and old_alias is not None
            and allocator._release_guard_reason(
                old_record,
                [old_alias],
                [observation],
                refresh_observed=False,
            )
            == "code_still_programmed"
            and after.code_for_identity(alias_key) is None
            and after.code_for_identity("target-booking") == "4729"
        )

    migrated = await async_commit_registry_snapshot(
        allocator,
        store,
        stage_alias_transfer,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(
            authorize_owner_transition=authorize_observed_adoption,
            safety_transition=record_alias_transfer,
        ),
    )

    assert migrated.state is ProtectionLoadState.VALID_V2
    assert allocator._registry.code_for_identity(alias_key) is None
    assert allocator._registry.code_for_identity("target-booking") == "4729"
    assert allocator._registry.code_for_identity("later-owner") == "6813"
    durable = store.loaded_result
    assert durable is not None and durable.data is not None
    assert durable.data["tombstones"][-1]["original_km_entry_id"] == "km-shared"


async def test_staged_registry_and_exclusions_publish_only_after_ack(
    hass,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The protected write completes before a fake consumer sees new owners."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    original_registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator = SimpleNamespace(_lock=lock, _registry=original_registry)
    owner = _owner("rc-a", "booking-a", slot=4)
    record = AllocationRecord(
        code="4729",
        code_ref="opaque-code-ref",
        encoding_salt_value="rc-a",
        owners=[owner],
        created_at="2026-11-21T00:00:00+00:00",
        updated_at="2026-11-21T00:00:00+00:00",
    )

    def add_owner(candidate: AllocationRegistry) -> None:
        """Add the staged owner to the candidate registry."""
        candidate.records[record.code] = record

    exclusions = [
        {
            "rc_entry_id": "rc-a",
            "slots": [{"slot": 7, "reason": "unreadable"}],
        }
    ]
    durable_write = registry_commit._write_prepared_transaction

    def verify_not_published_before_ack(prepared):
        """Confirm publication remains deferred until the durable write."""
        assert allocator._registry is original_registry
        assert allocator._registry.records == {}
        result = durable_write(prepared)
        assert allocator._registry is original_registry
        return result

    monkeypatch.setattr(
        registry_commit,
        "_write_prepared_transaction",
        verify_not_published_before_ack,
    )
    committed = await async_commit_registry_snapshot(
        allocator,
        store,
        add_owner,
        exclusions,
        current_exclusion_snapshot=_snapshot_provider(exclusions),
    )

    assert committed.state is ProtectionLoadState.VALID_V2
    assert allocator._registry is not original_registry
    assert allocator._registry.records["4729"].owners == [owner]
    envelope = json.loads((storage / "rental_control.code_registry").read_bytes())
    assert envelope["data"]["schema_version"] == 2
    assert envelope["data"]["exclusions"] == exclusions
    assert envelope["data"]["ledger"]["records"][0]["owners"][0]["identity_key"] == (
        "booking-a"
    )
    assert store.loaded_result is not None
    assert store.loaded_result.transaction_id == committed.transaction_id


async def test_stale_exclusion_snapshot_rejects_before_storage_io(
    hass,
    tmp_path: Path,
) -> None:
    """A stale captured exclusion list never reaches protected storage."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    original_registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator = SimpleNamespace(_lock=lock, _registry=original_registry)
    registry_bytes = (storage / "rental_control.code_registry").read_bytes()
    changed = [
        {
            "rc_entry_id": "rc-a",
            "slots": [{"slot": 7, "reason": "unreadable"}],
        }
    ]
    called = False

    def stage(_candidate: AllocationRegistry) -> None:
        """Track whether stale exclusions allow candidate construction."""
        nonlocal called
        called = True

    def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
        """Return the live config state, newer than the caller's capture."""
        return 2, changed

    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage,
        [],
        current_exclusion_snapshot=current_snapshot,
    )

    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == "snapshot_exclusions_changed"
    assert not called
    assert (storage / "rental_control.code_registry").read_bytes() == registry_bytes
    assert allocator._registry is original_registry


async def test_exclusion_change_before_locked_preflight_rejects_without_io(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued config change is rejected under both locks before disk writes."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    original_registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator = SimpleNamespace(_lock=lock, _registry=original_registry)
    registry_path = storage / "rental_control.code_registry"
    marker_path = storage / "rental_control.code_registry_protection"
    registry_bytes = registry_path.read_bytes()
    marker_bytes = marker_path.read_bytes()
    current: list[Any] = [1, []]
    event_loop_thread = threading.get_ident()
    provider_threads: list[int] = []
    writes: list[object] = []

    def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
        """Read HA-owned config only from the event-loop thread."""
        provider_threads.append(threading.get_ident())
        assert threading.get_ident() == event_loop_thread
        return current[0], copy.deepcopy(current[1])

    def stage(candidate: AllocationRegistry) -> None:
        """Create a candidate so rejection proves it was never published."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="staged-code-ref",
            encoding_salt_value="rc-a",
            owners=[_owner("rc-a", "stale-exclusion", slot=4)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    original_async_commit = store.async_commit

    async def change_exclusions_after_unlocked_check(envelope, **kwargs):
        """Change HA config after the caller's last check, before lock acquire."""
        current[:] = [
            2,
            [
                {
                    "rc_entry_id": "rc-a",
                    "slots": [{"slot": 7, "reason": "changed"}],
                }
            ],
        ]
        return await original_async_commit(envelope, **kwargs)

    original_write = registry_commit._write_prepared_transaction

    def track_write(prepared):
        """Record whether any marker/envelope transaction is submitted."""
        writes.append(prepared)
        return original_write(prepared)

    monkeypatch.setattr(store, "async_commit", change_exclusions_after_unlocked_check)
    monkeypatch.setattr(registry_commit, "_write_prepared_transaction", track_write)

    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage,
        [],
        current_exclusion_snapshot=current_snapshot,
    )

    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == "snapshot_exclusions_changed"
    assert writes == []
    assert registry_path.read_bytes() == registry_bytes
    assert marker_path.read_bytes() == marker_bytes
    assert allocator._registry is original_registry
    assert allocator._registry.records == {}
    assert store.authorization_state.value == "ready"
    assert store.loaded_result is not None
    assert store.loaded_result.transaction_id == _BASE_TX
    assert provider_threads
    assert all(thread_id == event_loop_thread for thread_id in provider_threads)


async def test_exclusion_change_before_publication_freezes_snapshot(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config generation change during I/O cannot publish the stale snapshot."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    original_registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator = SimpleNamespace(_lock=lock, _registry=original_registry)
    current: list[Any] = [3, []]
    event_loop_thread = threading.get_ident()
    provider_threads: list[int] = []
    durable_write = registry_commit._write_prepared_transaction

    def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
        """Read a pre-serialized event-loop snapshot without worker HA access."""
        provider_threads.append(threading.get_ident())
        assert threading.get_ident() == event_loop_thread
        return current[0], copy.deepcopy(current[1])

    def stage(candidate: AllocationRegistry) -> None:
        """Add one staged owner to the candidate registry."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="staged-code-ref",
            encoding_salt_value="rc-a",
            owners=[_owner("rc-a", "stale-snapshot", slot=4)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    def change_config_then_write(prepared):
        """Simulate an event-loop exclusion update while storage is pending."""
        current[:] = [
            4,
            [
                {
                    "rc_entry_id": "rc-a",
                    "slots": [{"slot": 7, "reason": "changed"}],
                }
            ],
        ]
        return durable_write(prepared)

    monkeypatch.setattr(
        registry_commit,
        "_write_prepared_transaction",
        change_config_then_write,
    )
    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage,
        [],
        current_exclusion_snapshot=current_snapshot,
    )

    assert result.state is ProtectionLoadState.PROTECTIVE_UNKNOWN
    assert result.failure_code == "snapshot_projection_failed"
    assert allocator._registry is original_registry
    assert allocator._registry.records == {}
    assert store.authorization_state.value == "protective_unknown"
    assert provider_threads
    assert all(thread_id == event_loop_thread for thread_id in provider_threads)


async def test_snapshot_rejects_live_base_change_before_storage_io(
    hass,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A candidate staged from stale live state cannot overwrite a newer owner."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    registry = AllocationRegistry(code_ref_salt="persisted-code-reference-salt")
    allocator = SimpleNamespace(_lock=lock, _registry=registry)
    owner = _owner("rc-a", "newer-booking", slot=5)

    def stage_unrelated_owner(candidate: AllocationRegistry) -> None:
        """Stage a separate owner that must not overwrite live changes."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="staged-code-ref",
            encoding_salt_value="rc-a",
            owners=[_owner("rc-a", "staged-booking", slot=4)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    original_commit = store.async_commit

    async def change_live_registry_before_commit(envelope, **kwargs):
        """Simulate a newer allocator mutation before store preflight."""
        async with lock:
            registry.records["6813"] = AllocationRecord(
                code="6813",
                code_ref="newer-code-ref",
                encoding_salt_value="rc-a",
                owners=[owner],
            )
        return await original_commit(envelope, **kwargs)

    monkeypatch.setattr(store, "async_commit", change_live_registry_before_commit)
    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage_unrelated_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
    )

    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == "registry_changed"
    durable = json.loads((storage / "rental_control.code_registry").read_bytes())
    assert durable["data"]["transaction_id"] == _BASE_TX
    assert "6813" in allocator._registry.records
    assert "4729" not in allocator._registry.records


async def test_snapshot_rejects_a_store_with_a_different_allocator_lock(
    hass,
    tmp_path: Path,
) -> None:
    """Publication cannot race when a store fails to share the allocator lock."""
    storage = tmp_path / ".storage"
    store, _store_lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        _lock=asyncio.Lock(),
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    assert not store.uses_async_lock(allocator._lock)
    called = False

    def stage(_candidate: AllocationRegistry) -> None:
        """Record whether staging ran despite a lock mismatch."""
        nonlocal called
        called = True

    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
    )

    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == "allocator_lock_mismatch"
    assert not called


async def test_uncertain_snapshot_write_does_not_publish_staged_registry(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambiguous durable outcome freezes protection and keeps live owners intact."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    original_registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator = SimpleNamespace(_lock=lock, _registry=original_registry)

    def stage_owner(candidate: AllocationRegistry) -> None:
        """Stage an owner whose uncertain write must not be published."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="staged-code-ref",
            encoding_salt_value="rc-a",
            owners=[_owner("rc-a", "booking-a", slot=4)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    def fail_after_possible_write(_prepared):
        """Return ambiguity after a write may already have occurred."""
        return ProtectionLoadResult(
            ProtectionLoadState.PROTECTIVE_UNKNOWN,
            failure_code="envelope_write_failed",
        )

    monkeypatch.setattr(
        registry_commit,
        "_write_prepared_transaction",
        fail_after_possible_write,
    )
    result = await async_commit_registry_snapshot(
        allocator,
        store,
        stage_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
    )

    assert result.state is ProtectionLoadState.PROTECTIVE_UNKNOWN
    assert allocator._registry is original_registry
    assert allocator._registry.records == {}
    assert store.authorization_state.value == "protective_unknown"


def test_pure_ledger_serializer_does_not_invent_missing_salt() -> None:
    """A missing persisted salt is not replaced while preparing protected state."""
    registry = AllocationRegistry()

    with pytest.raises(ValueError, match="salt is missing"):
        serialize_registry_ledger(registry)

    assert registry.code_ref_salt == ""


async def test_transition_allows_exclusions_but_rejects_unproven_owner_loss(
    hass,
    tmp_path: Path,
) -> None:
    """Acknowledged owner and exclusion state cannot disappear silently."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    owner = _owner("rc-a", "booking-a", slot=4)

    def add_owner(candidate: AllocationRegistry) -> None:
        """Add the owner whose loss requires an exact transition proof."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="opaque-code-ref",
            encoding_salt_value="rc-a",
            owners=[copy.deepcopy(owner)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    exclusions = [{"rc_entry_id": "rc-a", "slots": [{"slot": 7, "reason": None}]}]
    first = await async_commit_registry_snapshot(
        allocator,
        store,
        add_owner,
        exclusions,
        current_exclusion_snapshot=_snapshot_provider(exclusions),
    )
    assert first.state is ProtectionLoadState.VALID_V2
    prior = store.loaded_result
    assert prior is not None and prior.data is not None

    missing_owner = copy.deepcopy(prior.data)
    missing_owner["ledger"]["records"] = []
    assert not validate_snapshot_transition(prior.data, missing_owner)

    changed_exclusions = copy.deepcopy(prior.data)
    changed_exclusions["exclusions"] = []
    assert validate_snapshot_transition(prior.data, changed_exclusions)

    updated = await async_commit_registry_snapshot(
        allocator,
        store,
        lambda _candidate: None,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
    )
    assert updated.state is ProtectionLoadState.VALID_V2
    assert store.loaded_result is not None
    assert store.loaded_result.data is not None
    assert store.loaded_result.data["exclusions"] == []


@pytest.mark.parametrize(
    ("failure", "failure_code"),
    (
        ("lock_mismatch", "allocator_lock_mismatch"),
        ("invalid_exclusions", "snapshot_invalid"),
        ("provider_raises", "snapshot_exclusions_changed"),
        ("mutation_raises", "snapshot_precondition_failed"),
        ("event_loop_preflight_raises", "snapshot_precondition_failed"),
    ),
)
async def test_snapshot_preconditions_fail_closed_without_publishing(
    hass,
    tmp_path: Path,
    failure: str,
    failure_code: str,
) -> None:
    """Broken snapshot inputs and callback failures leave the baseline intact."""
    store, lock = await _ready_store(hass, tmp_path / ".storage")
    allocator = SimpleNamespace(
        hass=hass,
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    baseline = copy.deepcopy(allocator._registry)
    original = store.loaded_result
    assert original is not None
    current_snapshot = _snapshot_provider([])
    exclusions: list[dict[str, Any]] = []
    hooks = SnapshotCommitHooks()

    def no_mutation(_candidate: AllocationRegistry) -> None:
        """Leave the staged registry unchanged."""

    mutate_callback: Callable[[AllocationRegistry], None] = no_mutation
    commit_store = store

    if failure == "lock_mismatch":
        commit_store = ProtectedRegistryStore(
            hass,
            asyncio.Lock(),
            storage_dir=tmp_path / ".storage",
        )
    elif failure == "invalid_exclusions":
        exclusions = [{}]
    elif failure == "provider_raises":

        def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
            """Model an unavailable exclusion provider."""
            raise RuntimeError("private exclusion provider details")
    elif failure == "mutation_raises":

        def fail_mutation(_candidate: AllocationRegistry) -> None:
            """Model an exception before a staged owner can be committed."""
            raise RuntimeError("private mutation failure")

        mutate_callback = fail_mutation
    elif failure == "event_loop_preflight_raises":
        hooks = SnapshotCommitHooks(
            event_loop_preflight=lambda: (_ for _ in ()).throw(
                RuntimeError("private event-loop evidence")
            )
        )

    result = await async_commit_registry_snapshot(
        allocator,
        commit_store,
        mutate_callback,
        exclusions,
        current_snapshot,
        hooks=hooks,
    )

    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == failure_code
    assert allocator._registry == baseline
    assert store.loaded_result is original


async def test_exclusion_change_after_staging_prevents_snapshot_commit(
    hass,
    tmp_path: Path,
) -> None:
    """A changed config epoch between staging and commit is not published."""
    store, lock = await _ready_store(hass, tmp_path / ".storage")
    allocator = SimpleNamespace(
        hass=hass,
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    original = store.loaded_result
    assert original is not None
    calls = 0

    def current_snapshot() -> tuple[int, list[dict[str, Any]]]:
        """Change the config generation after initial staging."""
        nonlocal calls
        calls += 1
        return (1 if calls < 3 else 2), []

    result = await async_commit_registry_snapshot(
        allocator,
        store,
        lambda _candidate: None,
        [],
        current_snapshot,
    )

    assert calls == 3
    assert result.state is ProtectionLoadState.UNAVAILABLE
    assert result.failure_code == "snapshot_exclusions_changed"
    assert allocator._registry.code_ref_salt == "persisted-code-reference-salt"
    assert store.loaded_result is original


def test_snapshot_owner_guard_fails_closed_for_malformed_and_raised_callbacks() -> None:
    """Malformed owner indexes and exceptions cannot bypass release authorization."""
    empty: dict[str, Any] = {"ledger": {"records": []}}
    malformed = {"ledger": {"records": [{"owners": [None]}]}}

    assert snapshot_requires_owner_authorization(None, empty) is False
    assert not snapshot_requires_owner_authorization(empty, empty)
    assert snapshot_requires_owner_authorization(malformed, empty)
    assert authorize_snapshot_owner_transition(None, empty, None)
    assert authorize_snapshot_owner_transition(empty, empty, None)
    assert not authorize_snapshot_owner_transition(malformed, empty, None)
    assert authorize_snapshot_owner_transition(malformed, empty, lambda: True)
    assert not authorize_snapshot_owner_transition(
        malformed,
        empty,
        lambda: (_ for _ in ()).throw(RuntimeError("private guard error")),
    )


async def test_snapshot_transition_rejects_changed_code_salt_and_owner_provenance(
    hass,
    tmp_path: Path,
) -> None:
    """Neither ledger salt nor immutable owner provenance may change in place."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    owner = _owner("rc-a", "booking-provenance", slot=4)

    def add_owner(candidate: AllocationRegistry) -> None:
        """Stage a new owner whose authorization is deliberately refused."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="opaque-code-ref",
            encoding_salt_value="rc-a",
            owners=[copy.deepcopy(owner)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    committed = await async_commit_registry_snapshot(
        allocator,
        store,
        add_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
    )
    assert committed.state is ProtectionLoadState.VALID_V2
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    prior = loaded.data

    changed_salt = copy.deepcopy(prior)
    changed_salt["ledger"]["code_ref_salt"] = "different-persisted-salt"
    assert not validate_snapshot_transition(prior, changed_salt)

    changed_origin = copy.deepcopy(prior)
    changed_origin["ledger"]["records"][0]["owners"][0]["origin"] = (
        AllocationOrigin.PREFERRED.value
    )
    assert not validate_snapshot_transition(prior, changed_origin)

    changed_first_seen = copy.deepcopy(prior)
    changed_first_seen["ledger"]["records"][0]["owners"][0]["first_seen"] = (
        "2026-11-22T00:00:00+00:00"
    )
    assert not validate_snapshot_transition(prior, changed_first_seen)


async def test_slot_held_consumer_and_sweep_transition_do_not_deadlock(
    hass,
    tmp_path: Path,
) -> None:
    """A contended sweep rejects quickly; slot-held commit and fresh retry proceed."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        hass=hass,
        _lock=lock,
        _mutation_lock=asyncio.Lock(),
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    owner = _owner("rc-a", "booking-release", slot=10)
    owner_record = AllocationRecord(
        code="4729",
        code_ref=code_ref_for("4729", allocator._registry.code_ref_salt),
        encoding_salt_value=owner.entry_id,
        code_length=4,
        owners=[owner],
        created_at="2026-11-21T00:00:00+00:00",
        updated_at="2026-11-21T00:00:00+00:00",
    )
    pending: dict[int, int] = {}
    hass.data.setdefault(DOMAIN, {})["rc-a"] = {
        "coordinator": SimpleNamespace(
            event_overrides=SimpleNamespace(_slot_operations_pending=pending)
        )
    }

    def add_owner_and_fence(
        candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Stage one exact owner and its original Keymaster slot fence."""
        candidate.records[owner_record.code] = copy.deepcopy(owner_record)
        references = ledger_allocation_references(
            data, owner.entry_id, owner.identity_key
        )
        assert references is not None
        data["pending_fences"].append(
            PendingSlotFence(
                fence_id="1" * 32,
                original_km_entry_id="km-a",
                slot=10,
                rc_entry_id=owner.entry_id,
                owner_ref=references[0],
                allocation_ref=references[1],
                created_transaction_id=transaction_id,
                created_generation=generation,
                fence_type="allocation",
            ).to_record()
        )

    initial = await async_commit_registry_snapshot(
        allocator,
        store,
        lambda candidate: candidate.records.update(
            {owner_record.code: copy.deepcopy(owner_record)}
        ),
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(safety_transition=add_owner_and_fence),
    )
    assert initial.state is ProtectionLoadState.VALID_V2

    slot_held = asyncio.Event()
    allow_slot_commit = asyncio.Event()
    apply_results: list[ProtectionLoadResult] = []

    async def slot_held_consumer() -> None:
        """Model a verified apply pipeline through its protected commit."""
        async with async_keymaster_slot_operation(hass, "km-a", 10):
            slot_held.set()
            await allow_slot_commit.wait()

            def add_lockless_owner(candidate: AllocationRegistry) -> None:
                """Commit unrelated state while the consumer owns its slot."""
                lockless = AllocationOwner(
                    entry_id="rc-lockless",
                    identity_key="lockless-booking",
                    origin=AllocationOrigin.PREFERRED,
                    lockname=None,
                    slot=None,
                    lock_observed=False,
                    first_seen="2026-11-21T00:00:00+00:00",
                    last_seen="2026-11-21T00:00:00+00:00",
                )
                candidate.records["6731"] = AllocationRecord(
                    code="6731",
                    code_ref=code_ref_for("6731", allocator._registry.code_ref_salt),
                    encoding_salt_value="rc-lockless",
                    code_length=4,
                    owners=[lockless],
                    created_at="2026-11-21T00:00:00+00:00",
                    updated_at="2026-11-21T00:00:00+00:00",
                )

            apply_results.append(
                await async_commit_registry_snapshot(
                    allocator,
                    store,
                    add_lockless_owner,
                    [],
                    current_exclusion_snapshot=_snapshot_provider([]),
                )
            )

    apply_task = asyncio.create_task(slot_held_consumer())
    await asyncio.wait_for(slot_held.wait(), timeout=1)

    def remove_protected_owner(candidate: AllocationRegistry) -> None:
        """Stage the sweep's attempted owner release."""
        candidate.records.pop(owner_record.code)

    sweep_result = await asyncio.wait_for(
        async_commit_registry_snapshot(
            allocator,
            store,
            remove_protected_owner,
            [],
            current_exclusion_snapshot=_snapshot_provider([]),
            hooks=SnapshotCommitHooks(
                authorize_owner_transition=lambda _before, _after: True
            ),
        ),
        timeout=1,
    )
    assert sweep_result.state is ProtectionLoadState.UNAVAILABLE
    assert sweep_result.failure_code == "slot_operation_busy"
    assert pending == {}
    assert allocator._registry.records[owner_record.code].owners == [owner]

    allow_slot_commit.set()
    await asyncio.wait_for(apply_task, timeout=1)
    assert len(apply_results) == 1
    assert apply_results[0].state is ProtectionLoadState.VALID_V2
    assert "6731" in allocator._registry.records

    retried = await asyncio.wait_for(
        async_commit_registry_snapshot(
            allocator,
            store,
            remove_protected_owner,
            [],
            current_exclusion_snapshot=_snapshot_provider([]),
            hooks=SnapshotCommitHooks(
                authorize_owner_transition=lambda _before, _after: True
            ),
        ),
        timeout=1,
    )
    assert retried.state is ProtectionLoadState.VALID_V2
    assert "4729" not in allocator._registry.records
    assert "6731" in allocator._registry.records


async def test_guarded_slot_move_and_release_require_current_tombstones(
    hass,
    tmp_path: Path,
) -> None:
    """A guarded release publishes only with its exact durable fence resolution."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )
    owner = _owner("rc-a", "booking-release", slot=4)
    record = AllocationRecord(
        code="4729",
        code_ref="opaque-code-ref",
        encoding_salt_value="rc-a",
        owners=[copy.deepcopy(owner)],
        created_at="2026-11-21T00:00:00+00:00",
        updated_at="2026-11-21T00:00:00+00:00",
    )

    def add_owner(candidate: AllocationRegistry) -> None:
        """Add the owner that will be moved and subsequently released."""
        candidate.records[record.code] = copy.deepcopy(record)
        candidate.rebuild_index()

    def create_fence(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Create the initial persisted fence for the owner."""
        ledger = data["ledger"]
        assert isinstance(ledger, dict)
        ledger_record = ledger["records"][0]
        ledger_owner = ledger_record["owners"][0]
        owner_ref = ledger_owner_reference(data, ledger_record, ledger_owner)
        assert owner_ref is not None
        fence = PendingSlotFence(
            fence_id="1" * 32,
            original_km_entry_id="km-a",
            slot=4,
            rc_entry_id="rc-a",
            owner_ref=owner_ref,
            allocation_ref="allocation-ref-a",
            created_transaction_id=transaction_id,
            created_generation=generation,
            fence_type="allocation",
        )
        data["pending_fences"].append(fence.to_record())

    first = await async_commit_registry_snapshot(
        allocator,
        store,
        add_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(safety_transition=create_fence),
    )
    assert first.state is ProtectionLoadState.VALID_V2

    original = store.loaded_result
    assert original is not None and original.data is not None
    assert original.generation is not None
    prior_fence = original.data["pending_fences"][0]
    unapproved_data = copy.deepcopy(original.data)
    unapproved_data["ledger"]["records"] = []
    unapproved_data["transaction_id"] = "5" * 32
    unapproved_data["generation"] = original.generation + 1
    unapproved = await store.async_commit(
        {
            "version": 2,
            "minor_version": 1,
            "key": "rental_control.code_registry",
            "data": unapproved_data,
        }
    )
    assert unapproved.state is ProtectionLoadState.UNAVAILABLE
    assert unapproved.failure_code == "owner_transition_unauthorized"
    assert store.loaded_result is not None
    assert store.loaded_result.transaction_id == original.transaction_id

    moved_lockname = "lock.front_door_moved"

    def move_owner(candidate: AllocationRegistry) -> None:
        """Move the existing owner to the newly observed slot."""
        moved = candidate.record_for_identity(owner.identity_key)
        assert moved is not None
        moved_owner = next(
            item for item in moved.owners if item.identity_key == owner.identity_key
        )
        moved_owner.lockname = moved_lockname
        moved_owner.slot = 5

    def record_slot_move(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Resolve the old fence and create the new-slot fence."""
        data["pending_fences"] = []
        data["tombstones"].append(
            resolve_fence_to_tombstone(
                prior_fence,
                tombstone_id="2" * 32,
                resolved_transaction_id=transaction_id,
                resolved_generation=generation,
                resolution_kind="owner_released",
                retained_at="2026-11-21T00:01:00+00:00",
            )
        )
        ledger = data["ledger"]
        assert isinstance(ledger, dict)
        ledger_record = ledger["records"][0]
        ledger_owner = ledger_record["owners"][0]
        moved_ref = ledger_owner_reference(data, ledger_record, ledger_owner)
        assert moved_ref is not None
        data["pending_fences"].append(
            PendingSlotFence(
                fence_id="3" * 32,
                original_km_entry_id="km-a",
                slot=5,
                rc_entry_id="rc-a",
                owner_ref=moved_ref,
                allocation_ref="allocation-ref-b",
                created_transaction_id=transaction_id,
                created_generation=generation,
                fence_type="allocation",
            ).to_record()
        )

    old_slot_observation = CycleObservation(
        entry_id="rc-a",
        lockname=owner.lockname,
        managed_slots=frozenset({4}),
        observed_codes={},
        unreadable_slots=frozenset(),
    )
    new_slot_observation = CycleObservation(
        entry_id="rc-a",
        lockname=moved_lockname,
        managed_slots=frozenset({5}),
        observed_codes={},
        unreadable_slots=frozenset(),
    )

    def authorize_slot_move(
        prior_registry: AllocationRegistry,
        target_registry: AllocationRegistry,
    ) -> bool:
        """Require release-guard evidence for the slot move."""
        prior_record = prior_registry.record_for_identity(owner.identity_key)
        prior_owner = next(
            item
            for candidate_record in prior_registry.records.values()
            for item in candidate_record.owners
            if item.identity_key == owner.identity_key
        )
        moved_owner = next(
            item
            for candidate_record in target_registry.records.values()
            for item in candidate_record.owners
            if item.identity_key == owner.identity_key
        )
        return bool(
            prior_record is not None
            and release_guard_reason(
                prior_record,
                [prior_owner],
                [old_slot_observation],
                refresh_observed=False,
            )
            is None
            and moved_owner.lockname == moved_lockname
            and moved_owner.slot == 5
            and moved_owner.slot in new_slot_observation.managed_slots
            and moved_owner.slot not in new_slot_observation.unreadable_slots
            and prior_record.code not in new_slot_observation.observed_codes
        )

    moved = await async_commit_registry_snapshot(
        allocator,
        store,
        move_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(
            authorize_owner_transition=authorize_slot_move,
            safety_transition=record_slot_move,
        ),
    )
    assert moved.state is ProtectionLoadState.VALID_V2
    assert allocator._registry.record_for_identity(owner.identity_key) is not None
    moved_result = store.loaded_result
    assert moved_result is not None and moved_result.data is not None
    transition_locks = owner_transition_slots(
        SimpleNamespace(hass=hass),
        original.data,
        moved_result.data,
    )
    assert transition_locks == [
        OwnerTransitionLock("rc-a", 4, "km-a"),
        OwnerTransitionLock("rc-a", 5, "km-a"),
    ]
    hass.data[DOMAIN] = {
        "rc-a": {
            "coordinator": SimpleNamespace(
                event_overrides=SimpleNamespace(_slot_operations_pending=[])
            )
        }
    }
    unavailable_locks = owner_transition_slots(
        SimpleNamespace(hass=hass),
        original.data,
        moved_result.data,
    )
    assert isinstance(unavailable_locks, ProtectionLoadResult)
    assert unavailable_locks.failure_code == "operation_failed"
    hass.data.pop(DOMAIN)
    unfenced_move = copy.deepcopy(moved_result.data)
    unfenced_move["pending_fences"] = []
    assert original.data is not None
    assert not validate_snapshot_transition(original.data, unfenced_move)

    changed_replacement_provenance = copy.deepcopy(moved_result.data)
    moved_ledger = changed_replacement_provenance["ledger"]
    assert isinstance(moved_ledger, dict)
    moved_ledger["records"][0]["owners"][0]["first_seen"] = "2026-11-22T00:00:00+00:00"
    assert not validate_snapshot_transition(
        original.data, changed_replacement_provenance
    )
    prior_fence = moved_result.data["pending_fences"][0]

    def release_owner(candidate: AllocationRegistry) -> None:
        """Remove the owner only after its release guard succeeds."""
        assert candidate.release(owner.identity_key)

    def resolve_fence(
        _candidate: AllocationRegistry,
        data: dict[str, Any],
        transaction_id: str,
        generation: int,
    ) -> None:
        """Resolve the current fence in the target transaction."""
        data["pending_fences"] = []
        data["tombstones"].append(
            resolve_fence_to_tombstone(
                prior_fence,
                tombstone_id="4" * 32,
                resolved_transaction_id=transaction_id,
                resolved_generation=generation,
                resolution_kind="owner_released",
                retained_at="2026-11-21T00:02:00+00:00",
            )
        )

    observation = CycleObservation(
        entry_id="rc-a",
        lockname=moved_lockname,
        managed_slots=frozenset({5}),
        observed_codes={},
        unreadable_slots=frozenset(),
    )

    def authorize_release(
        prior_registry: AllocationRegistry,
        target_registry: AllocationRegistry,
    ) -> bool:
        """Authorize release only after observed state and guard checks."""
        prior_record = prior_registry.record_for_identity(owner.identity_key)
        prior_owner = next(
            candidate
            for candidate_record in prior_registry.records.values()
            for candidate in candidate_record.owners
            if candidate.identity_key == owner.identity_key
        )
        return bool(
            prior_record is not None
            and release_guard_reason(
                prior_record,
                [prior_owner],
                [observation],
                refresh_observed=False,
            )
            is None
            and target_registry.record_for_identity(owner.identity_key) is None
        )

    released = await async_commit_registry_snapshot(
        allocator,
        store,
        release_owner,
        [],
        current_exclusion_snapshot=_snapshot_provider([]),
        hooks=SnapshotCommitHooks(
            authorize_owner_transition=authorize_release,
            safety_transition=resolve_fence,
        ),
    )

    assert released.state is ProtectionLoadState.VALID_V2
    assert allocator._registry.record_for_identity(owner.identity_key) is None
    assert store.loaded_result is not None
    assert store.loaded_result.data is not None
    assert store.loaded_result.data["pending_fences"] == []
    assert (
        store.loaded_result.data["tombstones"][-1]["resolved_transaction_id"]
        == released.transaction_id
    )


def test_exclusion_serializer_preserves_values_and_rejects_malformed_history() -> None:
    """Snapshot capture is deterministic and never silently discards entries."""
    entries = [
        SimpleNamespace(
            entry_id="rc-b",
            data={
                CONF_EXCLUDED_SLOTS: [
                    {"slot": 9, "reason": "unreachable"},
                    {"slot": 3},
                ]
            },
        ),
        SimpleNamespace(entry_id="rc-a", data={}),
    ]

    assert serialize_exclusion_snapshots(entries) == [
        {
            "rc_entry_id": "rc-b",
            "slots": [
                {"slot": 3, "reason": None},
                {"slot": 9, "reason": "unreachable"},
            ],
        }
    ]

    malformed = SimpleNamespace(
        entry_id="rc-a",
        data={CONF_EXCLUDED_SLOTS: [{"slot": True, "reason": "invalid"}]},
    )
    with pytest.raises(ValueError, match="invalid exclusion record"):
        serialize_exclusion_snapshots([malformed])


async def test_owner_transition_slots_skip_only_unlocked_released_refs(
    hass,
) -> None:
    """Abandoned-lock owners stay unlocked; every other release still locks."""
    now = "2026-11-21T00:00:00+00:00"
    registry = AllocationRegistry(code_ref_salt="persisted-code-reference-salt")
    for code, entry_id, slot in (("1234", "rc-a", 4), ("5678", "rc-b", 6)):
        registry.records[code] = AllocationRecord(
            code=code,
            code_ref=code_ref_for(code, registry.code_ref_salt),
            encoding_salt_value=entry_id,
            owners=[
                AllocationOwner(
                    entry_id=entry_id,
                    identity_key=f"{entry_id}-owner",
                    origin=AllocationOrigin.ADOPTED,
                    lockname="old_lock",
                    slot=slot,
                    first_seen=now,
                    last_seen=now,
                )
            ],
            created_at=now,
            updated_at=now,
        )
    prior: dict[str, Any] = {
        "ledger": serialize_registry_ledger(registry),
        "pending_fences": [],
    }
    references: dict[str, str] = {}
    for index, record in enumerate(prior["ledger"]["records"], start=1):
        owner = record["owners"][0]
        reference = ledger_owner_reference(prior, record, owner)
        assert reference is not None
        references[owner["entry_id"]] = reference
        prior["pending_fences"].append(
            PendingSlotFence(
                fence_id=str(index) * 32,
                original_km_entry_id="km-old",
                slot=owner["slot"],
                rc_entry_id=owner["entry_id"],
                owner_ref=reference,
                allocation_ref=f"allocation-{index}",
                created_transaction_id="e" * 32,
                created_generation=1,
                fence_type="allocation",
            ).to_record()
        )
    target = copy.deepcopy(prior)
    target["ledger"]["records"] = []
    allocator = SimpleNamespace(hass=hass)

    assert owner_transition_slots(allocator, prior, target) == [
        OwnerTransitionLock("rc-a", 4, "km-old"),
        OwnerTransitionLock("rc-b", 6, "km-old"),
    ]
    assert owner_transition_slots(
        allocator,
        prior,
        target,
        unlocked_released_refs=frozenset({references["rc-a"]}),
    ) == [OwnerTransitionLock("rc-b", 6, "km-old")]
    assert (
        owner_transition_slots(
            allocator,
            prior,
            target,
            unlocked_released_refs=frozenset(references.values()),
        )
        == []
    )


_SHADOW_LOCK = "lock.shadowed"
_SHADOW_KM = "km-shadowed"


def _shadowed_slot_allocator(hass, *, stale_observed: bool = False) -> Any:
    """Return an allocator whose slot 4 carries a fenced and an unfenced owner."""
    allocator = DoorCodeAllocator(hass)
    allocator._registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    allocator._pending_adoption = set()
    allocator._gate_deadline = 0.0
    now = "2026-11-21T00:00:00+00:00"
    for identity, code, observed in (
        ("booking-live", "1111", True),
        ("booking-stale", "2222", stale_observed),
    ):
        allocator._registry.add_owner(
            code,
            4,
            AllocationOwner(
                entry_id="rc-a",
                identity_key=identity,
                origin=AllocationOrigin.ADOPTED,
                lockname=_SHADOW_LOCK,
                slot=4,
                lock_observed=observed,
                first_seen=now,
                last_seen=now,
            ),
            allocator.code_ref(code),
            now,
        )
    return allocator


def _snapshot_with_fence(
    registry: AllocationRegistry, fenced_identity: str = "booking-live"
) -> dict[str, Any]:
    """Serialize a registry with one allocation fence on the named owner."""
    data: dict[str, Any] = copy.deepcopy(_empty_envelope()["data"])  # type: ignore[arg-type]
    data["ledger"] = serialize_registry_ledger(registry)
    for record in data["ledger"]["records"]:
        for owner in record["owners"]:
            if owner["identity_key"] != fenced_identity:
                continue
            reference = ledger_owner_reference(data, record, owner)
            assert reference is not None
            data["pending_fences"].append(
                PendingSlotFence(
                    fence_id="f" * 32,
                    original_km_entry_id=_SHADOW_KM,
                    slot=owner["slot"],
                    rc_entry_id=owner["entry_id"],
                    owner_ref=reference,
                    allocation_ref="allocation-live",
                    created_transaction_id=_BASE_TX,
                    created_generation=1,
                    fence_type="allocation",
                ).to_record()
            )
    return data


def _cycle_successor(
    allocator: Any,
    prior: dict[str, Any],
    *,
    active_keys: set[str],
    rekeys: list[tuple[str, str]] | None = None,
    observed_code: str = "1111",
    generation: int = 2,
) -> tuple[Any, dict[str, Any]]:
    """Run one in-memory cycle and stage its successor as a commit would."""
    from custom_components.rental_control.allocator import issuance
    from custom_components.rental_control.allocator.models import CycleRequest
    from custom_components.rental_control.allocator.registry_snapshot_owner_transitions import (
        resolve_released_owner_fences,
    )

    observation = CycleObservation(
        entry_id="rc-a",
        lockname=_SHADOW_LOCK,
        managed_slots=frozenset({4}),
        observed_codes={observed_code: 4},
        unreadable_slots=frozenset(),
        keymaster_entry_id=_SHADOW_KM,
        keymaster_generation=1,
    )
    request = CycleRequest(
        observation=observation,
        adoptions=[
            AdoptionRequest(
                entry_id="rc-a",
                identity_key="booking-live",
                code=observed_code,
                code_length=4,
                lockname=_SHADOW_LOCK,
                slot=4,
            )
        ],
        rekeys=rekeys or [],
        allocations=[],
        active_keys=active_keys,
    )
    result = issuance._resolve_cycle_unlocked(allocator, request, persist=False)
    transaction_id = f"{generation:x}" * 32
    target = copy.deepcopy(prior)
    target.update(
        transaction_id=transaction_id,
        generation=generation,
        ledger=serialize_registry_ledger(allocator._registry),
    )
    resolve_released_owner_fences(
        prior, target, transaction_id=transaction_id, generation=generation
    )
    return result, target


async def test_sweep_releases_unfenced_owner_shadowed_by_fenced_slot(hass) -> None:
    """An unobserved, unfenced same-slot owner leaves without tombstone proof."""
    allocator = _shadowed_slot_allocator(hass)
    prior = _snapshot_with_fence(allocator._registry)

    result, target = _cycle_successor(allocator, prior, active_keys={"booking-live"})

    assert [item.identity_key for item in result.released.released] == ["booking-stale"]
    assert target["pending_fences"] == prior["pending_fences"]
    assert target["tombstones"] == []
    assert validate_snapshot_transition(prior, target)


async def test_unfenced_owner_leaves_with_its_released_fenced_sibling(hass) -> None:
    """Both owners of a slot may leave once the fenced one is proven released."""
    from custom_components.rental_control.allocator.registry_snapshot_owner_transitions import (
        resolve_released_owner_fences,
    )

    allocator = _shadowed_slot_allocator(hass)
    prior = _snapshot_with_fence(allocator._registry)
    allocator._registry.release("booking-live")
    allocator._registry.release("booking-stale")
    target = copy.deepcopy(prior)
    target.update(
        transaction_id="2" * 32,
        generation=2,
        ledger=serialize_registry_ledger(allocator._registry),
    )
    resolve_released_owner_fences(prior, target, transaction_id="2" * 32, generation=2)

    assert [item["resolution_kind"] for item in target["tombstones"]] == [
        "owner_released"
    ]
    assert validate_snapshot_transition(prior, target)
    target["tombstones"] = []
    target["pending_fences"] = []
    assert not validate_snapshot_transition(prior, target)


async def test_rekey_of_unfenced_shadowed_owner_is_valid(hass) -> None:
    """Re-keying the unfenced same-slot owner keeps the slot's fence intact."""
    allocator = _shadowed_slot_allocator(hass)
    prior = _snapshot_with_fence(allocator._registry)

    _result, target = _cycle_successor(
        allocator,
        prior,
        active_keys={"booking-live", "booking-renamed"},
        rekeys=[("booking-stale", "booking-renamed")],
    )

    assert allocator._registry.code_for_identity("booking-renamed") == "2222"
    assert allocator._registry.code_for_identity("booking-stale") is None
    assert target["pending_fences"] == prior["pending_fences"]
    assert validate_snapshot_transition(prior, target)


async def test_cross_entry_mismatch_alias_commits_and_clears(hass) -> None:
    """A hand-edited code owned by another entry is reserved, then released."""
    allocator = _shadowed_slot_allocator(hass)
    now = "2026-11-21T00:00:00+00:00"
    allocator._registry.add_owner(
        "3333",
        4,
        AllocationOwner(
            entry_id="rc-b",
            identity_key="booking-other",
            origin=AllocationOrigin.ADOPTED,
            lockname=_SHADOW_LOCK,
            slot=7,
            lock_observed=True,
            first_seen=now,
            last_seen=now,
        ),
        allocator.code_ref("3333"),
        now,
    )
    prior = _snapshot_with_fence(allocator._registry)
    active = {"booking-live", "booking-stale"}

    mismatch, edited = _cycle_successor(
        allocator, prior, active_keys=active, observed_code="3333"
    )

    assert mismatch.adopted["booking-live"].reason == "identity_code_mismatch"
    assert allocator._registry.code_for_identity("booking-live") == "1111"
    assert {owner.entry_id for owner in allocator._registry.records["3333"].owners} == {
        "rc-a",
        "rc-b",
    }
    assert validate_snapshot_transition(prior, edited)

    _restored, unseen = _cycle_successor(
        allocator, edited, active_keys=active, generation=3
    )

    alias = next(
        owner
        for owner in allocator._registry.records["3333"].owners
        if owner.entry_id == "rc-a"
    )
    assert alias.lock_observed is False
    assert validate_snapshot_transition(edited, unseen)

    _released, target = _cycle_successor(
        allocator, unseen, active_keys=active, generation=4
    )

    assert [
        owner.identity_key for owner in allocator._registry.records["3333"].owners
    ] == ["booking-other"]
    assert target["pending_fences"] == prior["pending_fences"]
    assert validate_snapshot_transition(unseen, target)


async def test_unproven_release_of_fenced_or_observed_owner_is_rejected(
    hass,
) -> None:
    """Shadowing never excuses a fenced, lock-observed, or unprotected owner."""
    allocator = _shadowed_slot_allocator(hass)
    prior = _snapshot_with_fence(allocator._registry)
    target = copy.deepcopy(prior)
    target.update(transaction_id="b" * 32, generation=2)
    fenced_dropped = copy.deepcopy(target)
    fenced_dropped["ledger"]["records"] = [
        record
        for record in fenced_dropped["ledger"]["records"]
        if record["owners"][0]["identity_key"] != "booking-live"
    ]
    assert not validate_snapshot_transition(prior, fenced_dropped)

    observed = _shadowed_slot_allocator(hass, stale_observed=True)
    observed_prior = _snapshot_with_fence(observed._registry)
    observed_target = copy.deepcopy(observed_prior)
    observed_target.update(transaction_id="b" * 32, generation=2)
    observed_target["ledger"]["records"] = [
        record
        for record in observed_target["ledger"]["records"]
        if record["owners"][0]["identity_key"] != "booking-stale"
    ]
    assert not validate_snapshot_transition(observed_prior, observed_target)

    unprotected = copy.deepcopy(observed_target)
    unprotected_prior = copy.deepcopy(prior)
    unprotected_prior["pending_fences"] = []
    unprotected["pending_fences"] = []
    for record in unprotected_prior["ledger"]["records"]:
        record["owners"][0]["lock_observed"] = False
    assert not validate_snapshot_transition(unprotected_prior, unprotected)


@pytest.mark.parametrize("commit_path", ("snapshot", "association"))
async def test_runtime_transition_after_pending_recovery_preserves_guidance(
    hass,
    tmp_path: Path,
    commit_path: str,
) -> None:
    """A runtime rejection can follow recovery that finalized a competing write."""
    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._protection_required = True
    allocator._registry = AllocationRegistry(
        code_ref_salt="persisted-code-reference-salt"
    )
    hass.data.setdefault(DOMAIN, {})[PROTECTED_REGISTRY_STORE] = store
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    target_data = copy.deepcopy(loaded.data)
    target_data.update(transaction_id="b" * 32, generation=2)
    target_data["pending_fences"].append(
        PendingSlotFence(
            fence_id="f" * 32,
            original_km_entry_id="other-lock",
            slot=7,
            rc_entry_id="other-entry",
            owner_ref="other-owner",
            allocation_ref="other-allocation",
            created_transaction_id="b" * 32,
            created_generation=2,
            fence_type="pending_clear",
        ).to_record()
    )
    target = prepare_exact_json_bytes(
        {
            "version": 2,
            "minor_version": 1,
            "key": STORE_CODE_REGISTRY_KEY,
            "data": target_data,
        }
    )
    assert target.data is not None and target.digest is not None
    registry_path = storage / STORE_CODE_REGISTRY_KEY
    marker_path = storage / "rental_control.code_registry_protection"
    prior = json.loads(marker_path.read_bytes())
    pending = prepare_exact_json_bytes(
        {
            "schema_version": 1,
            "activation_id": prior["activation_id"],
            "state": "pending",
            "prior": prior,
            "target_transaction_id": "b" * 32,
            "target_generation": 2,
            "target_digest": target.digest,
            "kind": "commit",
        }
    )
    assert pending.data is not None
    registry_path.write_bytes(target.data)
    marker_path.write_bytes(pending.data)

    if commit_path == "snapshot":
        result = await async_commit_registry_snapshot(
            allocator,
            store,
            lambda _candidate: None,
            [],
            current_exclusion_snapshot=_snapshot_provider([]),
        )
    else:
        transaction_id = "c" * 32
        previous = AssociationTuple(
            True, "lock.front_door", None, 0, None, AssociationMode.LEGACY_UNRESOLVED
        )
        current = AssociationTuple(
            True,
            "lock.front_door",
            "km-entry",
            1,
            transaction_id,
            AssociationMode.VERIFIED,
        )
        result = await store.async_commit_association(
            AssociationTransaction(
                transaction_id,
                2,
                _BASE_TX,
                (AssociationChange("rc-entry", previous, current),),
            )
        )

    assert result.state is ProtectionLoadState.PROTECTIVE_UNKNOWN
    assert result.failure_code == "snapshot_transition_invalid"
    assert store.authorization_state is ProtectionAuthorizationState.PROTECTIVE_UNKNOWN
    assert not store.operation_snapshot_ready()
    assert _protection_status_diagnostics(hass) == {
        "status": "protective_unknown",
        "next_step": "preserve_files_no_supported_restore_or_override",
        "failure_code": "snapshot_transition_invalid",
    }
    assert registry_path.read_bytes() == target.data
    assert marker_path.read_bytes() != pending.data
    finalized = json.loads(marker_path.read_bytes())
    assert finalized["state"] == "finalized"
    assert finalized["committed_transaction_id"] == "b" * 32
    allocation = await allocator.async_allocate(
        AllocationRequest(
            entry_id="test-entry",
            identity_key="test-reservation",
            preferred_code="4836",
            code_length=4,
        )
    )
    assert allocation.code is None
    assert allocation.reason == "protective_unknown"


async def test_rejected_self_built_transition_warns_once_and_retries(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successor RC built that fails validation withholds only that cycle."""
    from custom_components.rental_control.allocator import registry_safety_transitions

    storage = tmp_path / ".storage"
    store, lock = await _ready_store(hass, storage)
    allocator = SimpleNamespace(
        _lock=lock,
        _registry=AllocationRegistry(code_ref_salt="persisted-code-reference-salt"),
    )

    def add_owner(candidate: AllocationRegistry) -> None:
        """Adopt one owner."""
        candidate.records["4729"] = AllocationRecord(
            code="4729",
            code_ref="staged-code-ref",
            encoding_salt_value="rc-a",
            owners=[_owner("rc-a", "booking-a", slot=4)],
            created_at="2026-11-21T00:00:00+00:00",
            updated_at="2026-11-21T00:00:00+00:00",
        )

    def touch_owner(candidate: AllocationRegistry) -> None:
        """Make an otherwise authorized change that keeps the owner."""
        candidate.records["4729"].updated_at = "2026-11-22T00:00:00+00:00"

    provider = _snapshot_provider([])
    added = await async_commit_registry_snapshot(
        allocator, store, add_owner, [], current_exclusion_snapshot=provider
    )
    assert added.state is ProtectionLoadState.VALID_V2

    original = registry_safety_transitions._validate_ledger_transition
    monkeypatch.setattr(
        registry_safety_transitions,
        "_validate_ledger_transition",
        lambda _prior, _target: False,
    )
    with caplog.at_level("DEBUG"):
        first = await async_commit_registry_snapshot(
            allocator, store, touch_owner, [], current_exclusion_snapshot=provider
        )
        second = await async_commit_registry_snapshot(
            allocator, store, touch_owner, [], current_exclusion_snapshot=provider
        )

    for result in (first, second):
        assert result.state is ProtectionLoadState.UNAVAILABLE
        assert result.failure_code == "snapshot_transition_invalid"
    assert store.authorization_state.value == "ready"
    rejections = [
        record
        for record in caplog.records
        if "Withheld a registry update" in record.getMessage()
    ]
    assert [record.levelname for record in rejections] == ["WARNING", "DEBUG"]
    message = rejections[0].getMessage()
    assert "ledger safety check" in message
    assert "4729" not in message and "booking-a" not in message

    monkeypatch.setattr(
        registry_safety_transitions, "_validate_ledger_transition", original
    )
    retried = await async_commit_registry_snapshot(
        allocator, store, touch_owner, [], current_exclusion_snapshot=provider
    )
    assert retried.state is ProtectionLoadState.VALID_V2
    assert store.authorization_state.value == "ready"
    assert allocator._registry.records["4729"].updated_at.startswith("2026-11-22")
