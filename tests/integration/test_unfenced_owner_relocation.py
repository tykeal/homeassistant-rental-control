# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Move an unfenced adopted owner only when it provably holds nothing."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.registry_safety_transitions import (
    validate_snapshot_transition,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_owner_relocation import (
    async_relocate_owner_for_planned_set,
)

from tests.integration.test_owner_slot_relocation import _fences
from tests.integration.test_owner_slot_relocation import _location
from tests.integration.test_owner_slot_relocation import _set_properties
from tests.integration.test_owner_slot_relocation import _setup
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID

# Slots 16-19 stand for the field's managed slots 26-29.
_CODES = {"a": "3172", "b": "5284", "c": "6396", "d": "7408"}
_STALE = {"stale-16": ("1357", 16), "stale-18": ("2468", 18), "stale-19": ("9753", 19)}


def _owner(identity: str, slot: int, *, observed: bool = False) -> AllocationOwner:
    """Return an adopted owner of this entry on the verified lock."""
    now = datetime.now(UTC).isoformat()
    return AllocationOwner(
        entry_id=_RC_ENTRY_ID,
        identity_key=identity,
        origin=AllocationOrigin.ADOPTED,
        lockname=_KM_ENTRY_ID,
        slot=slot,
        lock_observed=observed,
        first_seen=now,
        last_seen=now,
    )


async def _prepare(hass: Any, identity: str, slot: int) -> Any:
    """Prepare the verified SET intent for ``identity`` at ``slot``."""
    return await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=slot,
        owner_identity_key=identity,
        required_properties=_set_properties(slot),
        allow_native_empty_text=True,
    )


async def _relocate(coordinator: Any, identity: str, slot: int) -> str | None:
    """Run the SET path's relocation of ``identity`` for ``slot``."""
    return await async_relocate_owner_for_planned_set(
        coordinator, slot, identity, _set_properties(slot)
    )


async def _field(hass: Any, tmp_path: Path) -> tuple[Any, Any, Any, Any]:
    """Build the field layout: A planned 16 from 19, C planned 18 from 16."""
    owners = [
        (_CODES["a"], _owner("a", 19)),
        (_CODES["b"], _owner("b", 17, observed=True)),
        (_CODES["c"], _owner("c", 16)),
        (_CODES["d"], _owner("d", 19, observed=True)),
    ]
    owners += [(code, _owner(key, slot)) for key, (code, slot) in _STALE.items()]
    coordinator, store, allocator, lock = await _setup(hass, tmp_path, owners)
    lock.pins.update({17: _CODES["b"], 19: _CODES["d"]})
    return coordinator, store, allocator, lock


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("order", [("a", "c"), ("c", "a")])
async def test_field_unfenced_adopted_owners_relocate(
    hass, tmp_path: Path, order: tuple[str, str]
) -> None:
    """Both planned slots are written once the owners provably hold nothing."""
    coordinator, store, allocator, lock = await _field(hass, tmp_path)
    planned = {"a": 16, "c": 18}

    for identity in order:
        slot = planned[identity]
        assert await _relocate(coordinator, identity, slot) is None
        assert _location(allocator, identity) == (_KM_ENTRY_ID, slot)
        assert await _prepare(hass, identity, slot) is not None
        # A repeated refresh finds the owner bound and does nothing more.
        assert await _relocate(coordinator, identity, slot) is None

    assert sorted(fence["slot"] for fence in _fences(store)) == [16, 18]
    assert store.loaded_result.data["tombstones"] == []
    assert lock.pins == {17: _CODES["b"], 19: _CODES["d"]}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("code_on_lock", "code_observed"),
        ("old_slot_unreadable", "source_unreadable"),
        ("target_observed_owner", "target_claimed"),
        ("pending_clear", "source_pending_clear"),
        ("fenced_elsewhere", "owner_unfenced"),
    ],
)
async def test_unfenced_relocation_still_fails_closed(
    hass, tmp_path: Path, case: str, reason: str
) -> None:
    """Any evidence the unfenced owner may hold the lock keeps it in place."""
    coordinator, store, allocator, lock = await _field(hass, tmp_path)
    # A valid fence of an unrelated owner serves as a template below.
    pins, lock.pins = lock.pins, {}
    assert await _prepare(hass, "stale-19", 19) is not None
    lock.pins = pins
    data = store.loaded_result.data
    allocation = data["pending_fences"][0]
    if case == "code_on_lock":
        lock.pins[16] = _CODES["c"]
    if case == "old_slot_unreadable":
        lock.unreadable.add(16)
    if case == "target_observed_owner":
        record = allocator._registry.record_for_identity("stale-18")
        record.owners[0].lock_observed = True
    if case == "pending_clear":
        data["pending_fences"].append(
            _with(
                allocation,
                slot=16,
                fence_type="pending_clear",
                owner_ref=_owner_ref(store, "stale-16"),
                fence_id="e" * 32,
            )
        )
    if case == "fenced_elsewhere":
        data["pending_fences"].append(
            _with(allocation, owner_ref=_owner_ref(store, "c"), fence_id="f" * 32)
        )
    ledger = [
        (owner.identity_key, owner.slot)
        for record in allocator._registry.records.values()
        for owner in record.owners
    ]
    fences = _fences(store)

    assert await _relocate(coordinator, "c", 18) == reason

    assert ledger == [
        (owner.identity_key, owner.slot)
        for record in allocator._registry.records.values()
        for owner in record.owners
    ]
    assert _fences(store) == fences
    assert await _prepare(hass, "c", 18) is None


def _owner_ref(store: Any, identity: str) -> str:
    """Return the stored serialized owner reference of ``identity``."""
    return _owner_ref_in(store.loaded_result.data, identity)


def _with(fence: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """Return a copy of ``fence`` with ``changes`` applied."""
    return {**fence, **changes}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    "tamper", ["none", "observed", "new_fence", "own_fence", "other_lock_fence"]
)
async def test_snapshot_validator_bounds_unfenced_move(
    hass, tmp_path: Path, tamper: str
) -> None:
    """The stored transition proves the move only with no fence or sighting."""
    coordinator, store, _allocator, _lock = await _field(hass, tmp_path)
    prior = deepcopy(store.loaded_result.data)
    assert await _relocate(coordinator, "c", 18) is None
    target = deepcopy(store.loaded_result.data)
    new_fence = target["pending_fences"][0]
    if tamper == "observed":
        owner = next(
            item
            for record in prior["ledger"]["records"]
            for item in record["owners"]
            if item["identity_key"] == "c"
        )
        owner["lock_observed"] = True
    if tamper == "new_fence":
        target["pending_fences"] = []
    if tamper == "other_lock_fence":
        new_fence["original_km_entry_id"] = "other-keymaster"
    if tamper == "own_fence":
        prior["pending_fences"].append(
            _with(
                new_fence,
                owner_ref=_owner_ref_in(prior, "c"),
                fence_id="d" * 32,
                created_transaction_id=prior["transaction_id"],
                created_generation=prior["generation"],
            )
        )
        target["pending_fences"].append(prior["pending_fences"][-1])

    assert validate_snapshot_transition(prior, target) is (tamper == "none")


def _owner_ref_in(data: dict[str, Any], identity: str) -> str:
    """Return the serialized owner reference of ``identity`` in ``data``."""
    references = ledger_allocation_references(data, _RC_ENTRY_ID, identity)
    assert references is not None
    return references[0]
