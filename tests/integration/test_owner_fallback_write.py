# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Write a guest's code past stale ledger bookkeeping, never past the lock."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.allocator.registry_snapshot import (
    SnapshotCommitHooks,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    async_commit_registry_snapshot,
)
from custom_components.rental_control.allocator.registry_snapshot import (
    serialize_exclusion_snapshots,
)
from custom_components.rental_control.keymaster_operation_fences import FenceTarget
from custom_components.rental_control.keymaster_operation_fences import (
    _current_exclusion_snapshot,
)
from custom_components.rental_control.keymaster_operation_fences import (
    append_operation_fence,
)
from custom_components.rental_control.keymaster_owner_fallback import (
    async_bind_owner_for_planned_set,
)

from tests.integration.test_owner_slot_relocation import _CODE
from tests.integration.test_owner_slot_relocation import _IDENTITY
from tests.integration.test_owner_slot_relocation import _fences
from tests.integration.test_owner_slot_relocation import _location
from tests.integration.test_owner_slot_relocation import _owner as _bare_owner
from tests.integration.test_owner_slot_relocation import _set_properties
from tests.integration.test_owner_slot_relocation import _setup
from tests.integration.test_unfenced_owner_relocation import _CODES
from tests.integration.test_unfenced_owner_relocation import _field
from tests.integration.test_unfenced_owner_relocation import _owner_ref
from tests.integration.test_unfenced_owner_relocation import _prepare
from tests.integration.test_unfenced_owner_relocation import _with
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID


async def _bind(coordinator: Any, identity: str, slot: int) -> str | None:
    """Run the SET path's owner binding of ``identity`` for ``slot``."""
    return await async_bind_owner_for_planned_set(
        coordinator, slot, identity, _set_properties(slot)
    )


def _observed(allocator: Any, identity: str) -> bool:
    """Return whether the ledger records ``identity`` as seen on the lock."""
    record = allocator._registry.record_for_identity(identity)
    return bool(record.owners[0].lock_observed)


async def _mark_observed(allocator: Any, *identities: str) -> None:
    """Durably leave stale sighting flags on the ``identities``' owners."""
    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    for identity in identities:
        record = staged._registry.record_for_identity(identity)
        record.owners[0].lock_observed = True
    result = await async_commit_staged_registry(allocator, baseline, staged)
    assert result.state is ProtectionLoadState.VALID_V2


def _ledger(allocator: Any) -> list[tuple[str, Any, bool]]:
    """Return every owner's location and sighting flag."""
    return [
        (owner.identity_key, owner.slot, owner.lock_observed)
        for record in allocator._registry.records.values()
        for owner in record.owners
    ]


async def _fence_template(hass: Any, store: Any, lock: Any) -> dict[str, Any]:
    """Return a valid allocation fence of an unrelated owner at slot 19."""
    pins, lock.pins = lock.pins, {}
    assert await _prepare(hass, "stale-19", 19) is not None
    lock.pins = pins
    return dict(store.loaded_result.data["pending_fences"][0])


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_field_stale_sightings_write_via_fallback(hass, tmp_path: Path) -> None:
    """The #1035 layout with stale sighting flags still gets its code written.

    The reservation's owner and the planned slot's other owner are both
    recorded as seen, yet a fresh read finds neither code on the lock.
    """
    coordinator, store, allocator, lock = await _field(hass, tmp_path)
    await _mark_observed(allocator, "c", "stale-18")

    assert await _bind(coordinator, "c", 18) is None

    assert _location(allocator, "c") == (_KM_ENTRY_ID, 18)
    assert not _observed(allocator, "stale-18")
    assert await _prepare(hass, "c", 18) is not None
    assert lock.pins == {17: _CODES["b"], 19: _CODES["d"]}
    # Further refreshes find the owner bound and commit nothing more.
    data = deepcopy(store.loaded_result.data)
    assert await _bind(coordinator, "c", 18) is None
    assert await _bind(coordinator, "c", 18) is None
    assert store.loaded_result.data == data


async def _persist_own_fence(hass: Any, store: Any, allocator: Any, slot: int) -> None:
    """Durably leave a stale allocation fence of owner C at ``slot``."""

    def safety_transition(
        _candidate: Any, data: dict[str, Any], transaction_id: str, generation: int
    ) -> None:
        """Append C's fence at ``slot`` under its current references."""
        references = ledger_allocation_references(data, _RC_ENTRY_ID, "c")
        assert references is not None
        target = FenceTarget(
            _KM_ENTRY_ID, slot, _RC_ENTRY_ID, *references[:2], "allocation"
        )
        append_operation_fence(data, target, transaction_id, generation)

    _generation, exclusions = _current_exclusion_snapshot(
        hass, serialize_exclusion_snapshots
    )
    result = await async_commit_registry_snapshot(
        allocator,
        store,
        lambda _candidate: None,
        exclusions,
        lambda: _current_exclusion_snapshot(hass, serialize_exclusion_snapshots),
        hooks=SnapshotCommitHooks(safety_transition=safety_transition),
    )
    assert result.state is ProtectionLoadState.VALID_V2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_stale_fence_elsewhere_is_resolved(hass, tmp_path: Path) -> None:
    """An own allocation fence at a slot proven free of the code is resolved."""
    coordinator, store, allocator, lock = await _field(hass, tmp_path)
    await _persist_own_fence(hass, store, allocator, 19)
    stale = _fences(store)[0]["fence_id"]

    assert await _bind(coordinator, "c", 18) is None

    assert _location(allocator, "c") == (_KM_ENTRY_ID, 18)
    tombstones = store.loaded_result.data["tombstones"]
    assert [(item["fence_id"], item["resolution_kind"]) for item in tombstones] == [
        (stale, "clear_confirmed")
    ]
    assert [fence["slot"] for fence in _fences(store)] == [18]
    assert await _prepare(hass, "c", 18) is not None
    assert lock.pins == {17: _CODES["b"], 19: _CODES["d"]}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("old_slot", [18, None])
async def test_stale_sighting_mismatch_writes(
    hass, tmp_path: Path, old_slot: int | None
) -> None:
    """The #1024/#1026 mismatches: a stale sighting of another or no slot."""
    lockname = _KM_ENTRY_ID if old_slot is not None else None
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, [(_CODE, _bare_owner(_IDENTITY, lockname, old_slot))]
    )
    await _mark_observed(allocator, _IDENTITY)

    assert await _bind(coordinator, _IDENTITY, 16) is None

    assert _location(allocator) == (_KM_ENTRY_ID, 16)
    assert not _observed(allocator, _IDENTITY)
    assert [fence["slot"] for fence in _fences(store)] == [16]
    assert await _prepare(hass, _IDENTITY, 16) is not None
    assert lock.pins == {}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("manual_override", "target_not_free"),
        ("code_on_lock", "code_observed"),
        ("slot_unreadable", "slots_unreadable"),
        ("pending_clear", "source_pending_clear"),
        ("target_code_on_lock", "target_claimed"),
        ("fence_other_lock", "owner_unfenced"),
        ("fence_target", "target_fenced"),
    ],
)
async def test_lock_evidence_still_refuses(
    hass, tmp_path: Path, case: str, reason: str
) -> None:
    """Nothing on the lock is overwritten and no unproven record is changed."""
    coordinator, store, allocator, lock = await _field(hass, tmp_path)
    allocation = await _fence_template(hass, store, lock)
    await _mark_observed(allocator, "c", "stale-18")
    fences = store.loaded_result.data["pending_fences"]
    if case == "manual_override":
        lock.pins[18] = "8642"
    if case == "code_on_lock":
        lock.pins[16] = _CODES["c"]
    if case == "slot_unreadable":
        lock.unreadable.add(17)
    if case == "pending_clear":
        owner_ref = _owner_ref(store, "stale-16")
        fences.append(
            _with(allocation, slot=16, fence_type="pending_clear", owner_ref=owner_ref)
        )
        fences[-1]["fence_id"] = "e" * 32
    if case == "target_code_on_lock":
        lock.pins[19] = "2468"
    if case == "fence_other_lock":
        owner_ref = _owner_ref(store, "c")
        fences.append(_with(allocation, owner_ref=owner_ref, fence_id="f" * 32))
        fences[-1]["original_km_entry_id"] = "other-keymaster"
    if case == "fence_target":
        fences.append(_with(allocation, slot=18, fence_id="f" * 32))
    ledger, before, pins = _ledger(allocator), _fences(store), dict(lock.pins)

    assert await _bind(coordinator, "c", 18) == reason

    assert _ledger(allocator) == ledger
    assert _fences(store) == before
    assert lock.pins == pins
    assert await _prepare(hass, "c", 18) is None
