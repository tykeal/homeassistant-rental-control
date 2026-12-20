# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""A fresh verified read of a managed slot outranks its stale bookkeeping."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.event_overrides_helpers.shell_apply_clear import (
    clear_owner_arguments,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_slot_read_truth import _stale_fences
from custom_components.rental_control.keymaster_slot_read_truth import (
    async_reconcile_slot_reads,
)

from tests.integration.test_owner_slot_relocation import _fences
from tests.integration.test_owner_slot_relocation import _location
from tests.integration.test_owner_slot_relocation import _owner as _lockless
from tests.integration.test_owner_slot_relocation import _setup
from tests.integration.test_stale_slot_clear import _observation
from tests.integration.test_stale_slot_clear import _reset_slot
from tests.integration.test_stale_slot_clear import _setup as _clear_setup
from tests.integration.test_unfenced_owner_relocation import _owner
from tests.integration.test_unfenced_owner_relocation import _prepare
from tests.integration.test_unfenced_owner_relocation import _relocate
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID

# Slots 16-19 stand for each field entry's four managed slots.
_STALE = "4821"
_CURRENT = "current-stay"
_NEW = "new-stay"
_ALIAS = f"{_CURRENT}:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:"


def _stay(identity: str, start: datetime, *, checked_in: bool = False):
    """Return an eligible listed stay starting at ``start``."""
    end = start + timedelta(days=3)
    return SimpleNamespace(
        identity_key=identity,
        eligible=True,
        checked_out=False,
        missing_count=0,
        fingerprint_history=set(),
        protected_active=checked_in,
        start=start,
        buffered_start=start,
        end=end,
        buffered_end=end,
    )


def _owners(store: Any) -> dict[str, tuple[int | None, bool]]:
    """Return every stored owner's slot and sighting."""
    return {
        owner["identity_key"]: (owner["slot"], owner["lock_observed"])
        for record in store.loaded_result.data["ledger"]["records"]
        for owner in record["owners"]
    }


async def _settled(coordinator: Any, store: Any) -> None:
    """Assert the pre-step converged: a repeat finds nothing to correct."""
    before = deepcopy(store.loaded_result.data)
    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None
    assert store.loaded_result.data == before


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("copy_slot", [18, None, 19])
async def test_field_a_stale_copy_is_cleared_beside_a_current_one(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_slot: int | None
) -> None:
    """Entry A: slot 16's stale PIN is cleared though slot 18 holds it too.

    A future overflow stay and a removed booking were adopted at slot 16;
    the current stay's own copy of the same PIN sits in slot 18. Only slot
    16 is cleared. Without the copy in slot 18 the PIN in slot 16 is the
    current stay's in-stay override and is kept, and so it is when the
    only other copy sits in a slot the current stay is not bound to.
    """
    alias_slot = 16 if copy_slot is None else 18
    owners = [
        (_STALE, _owner("removed-booking", 16, observed=True)),
        (_STALE, _owner("future-overflow", 16, observed=True)),
        (_STALE, _owner(f"{_ALIAS}{alias_slot}", alias_slot, observed=True)),
    ]
    coordinator, store, allocator, lock, entity_ids = await _clear_setup(
        hass, tmp_path, owners
    )
    coordinator.get_persisted_slot_mappings = dict
    if copy_slot is not None:
        lock.pins[copy_slot] = _STALE
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    now = datetime.now(UTC)
    stays = {
        _CURRENT: _stay(_CURRENT, now - timedelta(days=1), checked_in=True),
        "future-overflow": _stay("future-overflow", now + timedelta(days=5)),
    }
    action = SimpleNamespace(slot=16, identity_key=None, desired_id=None)
    arguments = clear_owner_arguments(coordinator, action, stays)
    assert arguments["current_keys"] == frozenset({_CURRENT})

    result = await coordinator.event_overrides._apply_clear(
        coordinator, 16, preflight_read=True, **arguments
    )

    if copy_slot != 18:
        assert result.unconfirmed and calls == []
        refusals = coordinator.event_overrides._set_refusals
        assert refusals[(16, "clear")] == "code_owner_current"
        assert lock.pins[16] == _STALE
        return
    assert result.confirmed and calls == [16]
    assert lock.pins == {18: _STALE}
    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(
            _observation(hass, lock), {_CURRENT, "future-overflow"}
        )
        released |= {item.identity_key for item in report.released}
    assert "removed-booking" in released
    assert allocator._registry.code_for_identity(f"{_ALIAS}18") == _STALE
    assert store.loaded_result.state is ProtectionLoadState.VALID_V2


async def _field_b(hass, tmp_path: Path, claimant: str = "ended-stay"):
    """Entry B: slot 16 read empty is still claimed by a stale sighting.

    The same PIN is shown in slot 19 for the current stay, so the claim
    to slot 16 is disproved by that slot's read.
    """
    owners = [
        ("5284", _owner(claimant, 16, observed=True)),
        ("5284", _owner(_CURRENT, 19, observed=True)),
        ("6396", _lockless(_NEW, None, None)),
    ]
    coordinator, store, allocator, lock = await _setup(hass, tmp_path, owners)
    lock.pins[19] = "5284"
    return coordinator, store, allocator, lock


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("claimant", ["ended-stay", f"{_ALIAS}16"])
async def test_field_b_disproved_claim_frees_the_planned_slot(
    hass, tmp_path: Path, claimant: str
) -> None:
    """The stale sighting is dropped, slot 16 is written, the conflict ends.

    The stale claim may be an ended stay's or an observed alias's.
    """
    coordinator, store, allocator, lock = await _field_b(hass, tmp_path, claimant)
    assert await _relocate(coordinator, _NEW, 16) == "target_claimed"

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None

    assert _owners(store)[claimant] == (16, False)
    assert _owners(store)[_CURRENT] == (19, True)
    await _settled(coordinator, store)
    assert await _relocate(coordinator, _NEW, 16) is None
    assert _location(allocator, _NEW) == (_KM_ENTRY_ID, 16)
    assert await _prepare(hass, _NEW, 16) is not None
    lock.pins[16] = "6396"
    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(_observation(hass, lock), {_CURRENT, _NEW})
        released |= {item.identity_key for item in report.released}
    assert released == {claimant}
    record = allocator._registry.record_for_identity(_CURRENT)
    assert [owner.identity_key for owner in record.owners] == [_CURRENT]
    assert lock.pins == {16: "6396", 19: "5284"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sighting_follows_the_owner_slot_read_alone(hass, tmp_path: Path) -> None:
    """A sole owner's sighting drops when only an untracked slot shows its PIN."""
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, [("5284", _owner("ended-stay", 16, observed=True))]
    )
    lock.pins[18] = "5284"

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None

    assert _owners(store)["ended-stay"] == (16, False)
    await allocator.async_sweep(_observation(hass, lock), set())
    record = allocator._registry.record_for_identity("ended-stay")
    assert record is not None and not record.owners[0].lock_observed
    await _settled(coordinator, store)
    assert lock.pins == {18: "5284"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_occupied_slot_with_another_code_is_never_overwritten(
    hass, tmp_path: Path
) -> None:
    """A slot showing an unknown PIN keeps it though its stale claim drops."""
    coordinator, store, allocator, lock = await _field_b(hass, tmp_path)
    lock.pins[16] = "9150"

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None

    assert _owners(store)["ended-stay"] == (16, False)
    assert await _relocate(coordinator, _NEW, 16) is not None
    assert await _prepare(hass, _NEW, 16) is None
    assert lock.pins[16] == "9150"


async def _field_c(hass, tmp_path: Path):
    """Entry C: three stays wait at empty slot 19 behind its two fences.

    The first stay's allocation and pending-clear fences sit at slot 19;
    the stays are planned to slots 17, 18 and 19.
    """
    owners = [
        ("3172", _owner("stay-a", 19)),
        ("5284", _owner("stay-b", 19)),
        ("7408", _owner("stay-c", 19)),
        ("2604", _owner("outside", 20, observed=True)),
    ]
    coordinator, store, allocator, lock = await _setup(hass, tmp_path, owners)
    assert await _prepare(hass, "stay-a", 19) is not None
    clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=19,
        owner_identity_key="stay-a",
        required_properties=(
            "button.code_slots:19.reset",
            "text.code_slots:19.name",
            "text.code_slots:19.pin",
        ),
        fence_type="pending_clear",
    )
    assert clear is not None
    return coordinator, store, allocator, lock


def _fence_types(store: Any) -> list[tuple[str, int]]:
    """Return the open fences' types and slots."""
    return sorted((fence["fence_type"], fence["slot"]) for fence in _fences(store))


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_field_c_empty_slot_releases_its_waiting_stays(
    hass, tmp_path: Path
) -> None:
    """Slot 19 read empty confirms its clear; all three stays are written.

    A clear left unconfirmed keeps only a local token, which the confirmed
    clear releases too.
    """
    coordinator, store, allocator, _lock = await _field_c(hass, tmp_path)
    overrides = coordinator.event_overrides
    overrides._pending_fences[19] = overrides._pending_clear_slots[19] = "unconfirmed"
    assert await _relocate(coordinator, "stay-b", 18) == "source_pending_clear"

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None

    assert 19 not in overrides._pending_fences
    assert 19 not in overrides._pending_clear_slots

    assert _fence_types(store) == [("allocation", 19)]
    assert [
        (item["fence_type"], item["resolution_kind"])
        for item in store.loaded_result.data["tombstones"]
    ] == [("pending_clear", "clear_confirmed")]
    await _settled(coordinator, store)
    for identity, slot in (("stay-a", 17), ("stay-b", 18)):
        assert await _relocate(coordinator, identity, slot) is None
        assert _location(allocator, identity) == (_KM_ENTRY_ID, slot)
        assert await _prepare(hass, identity, slot) is not None
    assert await _relocate(coordinator, "stay-c", 19) is None
    assert await _prepare(hass, "stay-c", 19) is not None
    assert [slot for _type, slot in _fence_types(store)] == [17, 18, 19]
    assert _owners(store)["outside"] == (20, True)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        ("unreadable", None),
        ("excluded", None),
        ("in_flight", None),
        ("unverified", "observation_not_current"),
    ],
)
async def test_unproven_slot_keeps_its_bookkeeping(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
    reason: str | None,
) -> None:
    """Without a fresh verified read of the slot nothing about it changes."""
    coordinator, store, _allocator, lock = await _field_c(hass, tmp_path)
    if condition == "unreadable":
        lock.unreadable.add(19)
    elif condition == "excluded":
        entry = coordinator.config_entry
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_EXCLUDED_SLOTS: [{"slot": 19, "reason": "x"}]},
        )
    elif condition == "in_flight":
        coordinator.event_overrides._slot_operations_pending[19] = 1
    else:
        monkeypatch.setattr(
            cycle_requests, "verified_observation_identity", lambda *_args: None
        )
    before = deepcopy(store.loaded_result.data)

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) == reason

    assert store.loaded_result.data == before
    assert _fence_types(store) == [("allocation", 19), ("pending_clear", 19)]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_other_entry_fences_are_never_resolved(hass, tmp_path: Path) -> None:
    """Another entry's fence on a slot read empty is left alone."""
    _coordinator, store, allocator, _lock = await _field_c(hass, tmp_path)
    data = store.loaded_result.data
    scope = (_RC_ENTRY_ID, _KM_ENTRY_ID, {19: ""}, {19})
    assert len(_stale_fences(allocator, data, _fences(store), scope)) == 1
    others = [{**fence, "rc_entry_id": "neighbor-rc"} for fence in _fences(store)]
    assert _stale_fences(allocator, data, others, scope) == ()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_alias_fence_on_empty_slot_is_resolved(hass, tmp_path: Path) -> None:
    """A bound alias's fence on a slot read empty no longer blocks its write.

    The alias's PIN is still on the lock in an untracked slot, so the alias
    and its code reservation stay; only the disproved fence is resolved.
    """
    alias = f"{_ALIAS}16"
    coordinator, store, allocator, lock = await _setup(
        hass,
        tmp_path,
        [
            ("5284", _owner(alias, 16, observed=True)),
            ("6396", _lockless(_NEW, None, None)),
        ],
    )
    assert await _prepare(hass, alias, 16) is not None
    lock.pins[18] = "5284"
    assert _fence_types(store) == [("allocation", 16)]

    assert await async_reconcile_slot_reads(coordinator, _RC_ENTRY_ID) is None

    assert _fence_types(store) == []
    assert _owners(store)[alias] == (16, False)
    assert allocator._registry.code_for_identity(alias) == "5284"
    await _settled(coordinator, store)
    assert await _relocate(coordinator, _NEW, 16) is None
    assert await _prepare(hass, _NEW, 16) is not None
    assert store.loaded_result.state is ProtectionLoadState.VALID_V2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_ended_owner_of_a_shared_pin_retires_when_both_slots_read_empty(
    hass, tmp_path: Path
) -> None:
    """An ended stay sharing the selected stay's PIN no longer blocks its move."""
    owners = [("5284", _owner("ended-stay", 16)), ("5284", _owner(_NEW, 17))]
    coordinator, _store, allocator, lock = await _setup(hass, tmp_path, owners)
    assert await _prepare(hass, "ended-stay", 16) is not None
    assert await _relocate(coordinator, _NEW, 18) == "owner_shared"

    report = await allocator.async_sweep(_observation(hass, lock), {_NEW})

    assert [item.identity_key for item in report.released] == ["ended-stay"]
    assert allocator._registry.code_for_identity(_NEW) == "5284"
    assert await _relocate(coordinator, _NEW, 18) is None
    assert _location(allocator, _NEW) == (_KM_ENTRY_ID, 18)
