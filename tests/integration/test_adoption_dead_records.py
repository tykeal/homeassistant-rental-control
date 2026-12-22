# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Stale registry records must not hold an entry's adoption forever (#1054)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control.allocator import registry_commit
from custom_components.rental_control.allocator import registry_mutation
from custom_components.rental_control.allocator import release_guard
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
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
from custom_components.rental_control.allocator.registry_safety_models import (
    PendingSlotFence,
)
from custom_components.rental_control.allocator.store import code_ref_for
from custom_components.rental_control.allocator.store import serialize_registry_ledger
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers import cycle_requests

ENTRY_A = "entry-a"
LOCK = "front"
# code -> owners as (entry, identity, slot, fenced)
OWNERS: dict[str, list[tuple[str, str, int, bool]]] = {
    # Current guests, issued and fenced before the upgrade.
    "7777": [(ENTRY_A, "guest-7", 7, True)],
    "8888": [(ENTRY_A, "guest-8", 8, True)],
    "9999": [(ENTRY_A, "guest-9", 9, True)],
    # Conflict whose code is still on slot 10 for the current guest.
    "2222": [(ENTRY_A, "guest-10", 10, True), (ENTRY_A, "stale-6", 6, False)],
    # Dead conflict: owners on slots 7 and 9, the code on neither.
    "1111": [(ENTRY_A, "stale-7", 7, False), (ENTRY_A, "stale-9", 9, False)],
    # Stale slot 6 records not seen on the lock.
    "6001": [(ENTRY_A, "old-6a", 6, True)],
    "6002": [(ENTRY_A, "old-6b", 6, False)],
    # Entries B and C share the lock and are already adopted.
    "4411": [("entry-b", "guest-b", 11, True)],
    "4414": [("entry-c", "guest-c", 14, True)],
}
PRESENT = {7: "7777", 8: "8888", 9: "9999", 10: "2222"}


async def _allocator(
    hass: Any,
    storage: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner_rows: dict[str, list[tuple[str, str, int, bool]]] | None = None,
) -> tuple[DoorCodeAllocator, ProtectedRegistryStore]:
    """Build an acknowledged protected store holding the stale records."""
    owner_rows = OWNERS if owner_rows is None else owner_rows
    lock = asyncio.Lock()
    registry = AllocationRegistry(code_ref_salt="issue-1054")
    for code, owners in owner_rows.items():
        for entry_id, identity, slot, _fenced in owners:
            registry.add_owner(
                code,
                4,
                AllocationOwner(
                    entry_id,
                    identity,
                    AllocationOrigin.ADOPTED,
                    LOCK,
                    slot,
                    lock_observed=identity.startswith("guest"),
                    first_seen="then",
                    last_seen="then",
                ),
                code_ref_for(code, registry.code_ref_salt),
                "then",
            )
    data: dict[str, Any] = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "generation": 1,
        "ledger": serialize_registry_ledger(registry),
        "associations": [],
        "attestations": [],
        "pending_fences": [],
        "holds": [],
        "tombstones": [],
        "pending_config": [],
    }
    for index, (entry_id, identity, slot, fenced) in enumerate(
        owner for owners in owner_rows.values() for owner in owners
    ):
        if not fenced:
            continue
        references = ledger_allocation_references(data, entry_id, identity)
        assert references is not None
        data["pending_fences"].append(
            PendingSlotFence(
                fence_id=f"{index:032x}",
                original_km_entry_id=LOCK,
                slot=slot,
                rc_entry_id=entry_id,
                owner_ref=references[0],
                allocation_ref=references[1],
                created_transaction_id=data["transaction_id"],
                created_generation=data["generation"],
                fence_type="allocation",
            ).to_record()
        )
    envelope = {
        "version": 2,
        "minor_version": 1,
        "key": "rental_control.code_registry",
        "data": data,
    }
    storage.mkdir(parents=True)
    assert (
        await async_commit_protection_transaction(lock, storage, envelope)
    ).state is ProtectionLoadState.VALID_V2
    store = ProtectedRegistryStore(hass, lock, storage_dir=storage)
    assert (await store.async_load()).state is ProtectionLoadState.VALID_V2
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = registry
    allocator._pending_adoption = {ENTRY_A}
    allocator._protection_required = True
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}
    monkeypatch.setattr(
        cycle_requests, "verified_observation_identity", lambda *_a: (LOCK, 1)
    )
    monkeypatch.setattr(
        registry_mutation,
        "get_keymaster_lifecycle",
        lambda *_a: SimpleNamespace(current=True),
    )
    return allocator, store


def _cycle(present: dict[int, str] = PRESENT) -> CycleRequest:
    """Read every managed slot of entry A and adopt the codes on 7-10."""
    return CycleRequest(
        observation=CycleObservation(
            entry_id=ENTRY_A,
            lockname=LOCK,
            managed_slots=frozenset(range(6, 11)),
            observed_codes={code: slot for slot, code in present.items()},
            unreadable_slots=frozenset(),
            keymaster_entry_id=LOCK,
            keymaster_generation=1,
            slot_codes=dict(present),
        ),
        adoptions=[
            AdoptionRequest(ENTRY_A, f"guest-{slot}", code, 4, LOCK, slot)
            for slot, code in present.items()
        ],
        rekeys=[],
        allocations=[
            AllocationRequest(ENTRY_A, "guest-new", "5555", 4, lockname=LOCK, slot=6)
        ],
        active_keys={*(f"guest-{slot}" for slot in present), "guest-new"},
    )


def _owners(allocator: DoorCodeAllocator) -> dict[str, set[str]]:
    """Index current owner identities by code."""
    return {
        code: {owner.identity_key for owner in record.owners}
        for code, record in allocator._registry.records.items()
    }


async def test_stale_records_do_not_withhold_adoption(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entry A adopts, issues and releases dead records in one refresh."""
    allocator, store = await _allocator(hass, tmp_path / ".storage", monkeypatch)

    result = await allocator.async_resolve_cycle(_cycle())

    assert result.blocked_reason is None
    assert ENTRY_A not in allocator._pending_adoption
    assert set(result.adopted) == {f"guest-{slot}" for slot in PRESENT}
    assert result.allocated["guest-new"].code == "5555"
    owners = _owners(allocator)
    assert "1111" not in owners
    assert "6002" not in owners
    assert "guest-10" in owners["2222"]
    assert "stale-6" not in owners["2222"]
    assert owners["4411"] == {"guest-b"}
    assert owners["4414"] == {"guest-c"}
    assert store.loaded_result is not None and store.loaded_result.data is not None
    assert (
        serialize_registry_ledger(allocator._registry)["records"]
        == (store.loaded_result.data["ledger"]["records"])
    )


async def test_refused_release_still_commits_adoption(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release the commit guard refuses is retained, not the whole cycle."""
    allocator, _store = await _allocator(hass, tmp_path / ".storage", monkeypatch)
    guard = DoorCodeAllocator._release_guard_reason

    def refuse_at_commit(
        self: DoorCodeAllocator,
        record: Any,
        owners: list[AllocationOwner],
        *args: Any,
        **kwargs: Any,
    ) -> str | None:
        """Refuse one stale owner only under the commit's joint judgement."""
        if kwargs.get("releasing") and owners[0].identity_key == "old-6b":
            return "adoption_conflict"
        return guard(self, record, owners, *args, **kwargs)

    monkeypatch.setattr(DoorCodeAllocator, "_release_guard_reason", refuse_at_commit)
    result = await allocator.async_resolve_cycle(_cycle())

    assert result.blocked_reason is None
    assert ENTRY_A not in allocator._pending_adoption
    assert result.allocated["guest-new"].code == "5555"
    assert _owners(allocator)["6002"] == {"old-6b"}
    assert "1111" not in _owners(allocator)
    assert [item.reason for item in result.released.retained] == ["adoption_conflict"]

    monkeypatch.setattr(DoorCodeAllocator, "_release_guard_reason", guard)
    retry = await allocator.async_resolve_cycle(_cycle())

    assert retry.blocked_reason is None
    assert "6002" not in _owners(allocator)


async def test_refused_adoption_move_preserves_binding_and_commits_other_codes(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sibling fences leave a booking's old lifecycle evidence ambiguous."""
    alias = f"returning:observed:{ENTRY_A}:{LOCK}:9"
    allocator, store = await _allocator(
        hass,
        tmp_path / ".storage",
        monkeypatch,
        owner_rows={
            "7777": [(ENTRY_A, "guest-7", 7, True)],
            "7001": [(ENTRY_A, "old-7", 7, True)],
            "9999": [
                (ENTRY_A, "returning", 7, False),
                (ENTRY_A, alias, 9, False),
                (ENTRY_A, "guest-previous", 9, False),
            ],
        },
    )
    request = _cycle({7: "7777", 8: "8888", 9: "9999", 10: "2222"})
    moved = replace(request.adoptions[2], identity_key="returning")
    request = replace(
        request,
        adoptions=[*request.adoptions[:2], moved, request.adoptions[3]],
        allocations=[
            *request.allocations,
            AllocationRequest(ENTRY_A, "returning", "4444", 4, lockname=LOCK, slot=9),
        ],
        # The former booking is no longer listed, but its code is still in slot 9.
        active_keys={"guest-7", "guest-8", "returning", "guest-10", "guest-new"},
    )
    assert store.loaded_result is not None and store.loaded_result.data is not None
    initial_fences = list(store.loaded_result.data["pending_fences"])

    result = await allocator.async_resolve_cycle(request)

    assert result.blocked_detail is None
    assert ENTRY_A not in allocator._pending_adoption
    assert result.allocated["guest-new"].code == "5555"
    assert result.adopted["guest-8"].code == "8888"
    assert result.adopted["returning"].code is None
    assert result.adopted["returning"].reason == "unverifiable_original_keymaster"
    assert "returning" not in result.allocated
    assert {
        (owner.identity_key, owner.slot, owner.lock_observed)
        for owner in allocator._registry.records["9999"].owners
    } == {
        ("returning", 7, False),
        (alias, 9, False),
        ("guest-previous", 9, True),
    }
    assert store.loaded_result is not None and store.loaded_result.data is not None
    assert store.loaded_result.data["pending_fences"] == initial_fences
    assert (
        store.loaded_result.data["ledger"]["records"]
        == (serialize_registry_ledger(allocator._registry)["records"])
    )


async def test_failed_commit_names_cause_and_logs_no_adoption(
    hass: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A withheld cycle reports why and logs nothing it did not commit."""
    allocator, _store = await _allocator(hass, tmp_path / ".storage", monkeypatch)
    monkeypatch.setattr(
        registry_commit, "_atomic_write_acknowledged", lambda *_a: False
    )
    caplog.set_level(logging.INFO)

    result = await allocator.async_resolve_cycle(_cycle())

    assert result.blocked_reason == "protective_unknown"
    assert result.blocked_detail
    assert ENTRY_A in allocator._pending_adoption
    assert "Adopted a shared allocation" not in caplog.text
    assert "Released shared allocation ownership" not in caplog.text


@pytest.mark.parametrize(
    ("elsewhere", "expected"), [(None, None), (8, "adoption_conflict")]
)
def test_dead_record_requires_code_absent_from_lock(
    elsewhere: int | None, expected: str | None
) -> None:
    """Owners of a record go together only if no read slot presents its code."""
    registry = AllocationRegistry(code_ref_salt="issue-1054")
    for identity, slot in (("stale-7", 7), ("stale-9", 9)):
        registry.add_owner(
            "1111",
            4,
            AllocationOwner(ENTRY_A, identity, AllocationOrigin.ADOPTED, LOCK, slot),
            code_ref_for("1111", registry.code_ref_salt),
            "then",
        )
    record = registry.records["1111"]
    present = dict(PRESENT)
    if elsewhere is not None:
        present[elsewhere] = "1111"
    observation = _cycle(present).observation

    assert (
        release_guard.release_guard_reason(
            record,
            [record.owners[0]],
            [observation],
            releasing={"stale-7", "stale-9"},
        )
        == expected
    )
