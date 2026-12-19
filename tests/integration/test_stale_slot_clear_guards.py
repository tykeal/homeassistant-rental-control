# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Guards on clearing a slot planned for no reservation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.event_overrides_helpers.shell_apply_clear import (
    clear_owner_arguments,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_owner_relocation import (
    async_relocate_owner_for_planned_set,
)

from tests.integration.test_owner_slot_relocation import _set_properties
from tests.integration.test_stale_slot_clear import _KM_ENTRY_ID
from tests.integration.test_stale_slot_clear import _RC_ENTRY_ID
from tests.integration.test_stale_slot_clear import _REMOVED
from tests.integration.test_stale_slot_clear import _SLOT
from tests.integration.test_stale_slot_clear import _STALE_CODE
from tests.integration.test_stale_slot_clear import _field_owners
from tests.integration.test_stale_slot_clear import _observation
from tests.integration.test_stale_slot_clear import _owner
from tests.integration.test_stale_slot_clear import _reset_slot
from tests.integration.test_stale_slot_clear import _setup

_ENDED = "ended-booking"
_NEXT = "next-booking"
_NEXT_CODE = "7395"
_CURRENT_ALIAS = f"current-booking:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"


async def _hand_slot_to_next(allocator, code: str) -> None:
    """Commit the next booking as an owner of ``code`` at the cleared slot."""
    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    staged._registry.add_owner(
        code,
        len(code),
        _owner(_NEXT, _SLOT),
        staged.code_ref(code),
        datetime.now(UTC).isoformat(),
    )
    added = await async_commit_staged_registry(allocator, baseline, staged)
    assert added.state is ProtectionLoadState.VALID_V2


async def _clear(hass, tmp_path: Path, monkeypatch, owners, planned, current):
    """Clear slot 16 as planned for no reservation; return result and resets."""
    coordinator, store, allocator, lock, entity_ids = await _setup(
        hass, tmp_path, owners
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        preflight_read=True,
        owner_identity_key=planned,
        current_keys=frozenset(current),
    )
    return coordinator, allocator, lock, result, calls


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("alias_current", "planned_current"),
    [(True, False), (False, True), (False, False)],
)
async def test_planned_owner_clear_still_keeps_in_stay_alias(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias_current: bool,
    planned_current: bool,
) -> None:
    """A slot's own planned owner clears it unless a current alias holds it.

    The plan decides for the planned owner itself, as before, but an
    operator's code recorded for a current stay is never cleared.
    """
    owners = [
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
        (_STALE_CODE, _owner(_CURRENT_ALIAS, _SLOT)),
    ]
    current = {"current-booking"} if alias_current else set()
    current |= {_ENDED} if planned_current else set()
    coordinator, _allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners, _ENDED, current
    )

    refusals = coordinator.event_overrides._set_refusals
    if alias_current:
        assert result.unconfirmed and calls == [] and lock.pins[_SLOT]
        assert refusals[(_SLOT, "clear")] == "code_owner_current"
    else:
        assert result.confirmed and calls == [_SLOT]
        assert (_SLOT, "clear") not in refusals


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_planned_owner_clear_keeps_other_current_owner_code(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the planned owner is left to the plan; other current owners win."""
    owners = [
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
        (_STALE_CODE, _owner("current-guest", None)),
    ]
    coordinator, _allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners, _ENDED, {"current-guest"}
    )

    assert result.unconfirmed and calls == [] and lock.pins[_SLOT] == _STALE_CODE
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_SLOT, "clear")] == "code_owner_current"


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("planned", [None, _ENDED])
async def test_other_entry_bound_to_slot_blocks_clear(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planned: str | None
) -> None:
    """Another entry's record bound to the slot, even for another code, wins."""
    neighbor = replace(_owner("neighbor-booking", _SLOT), entry_id="neighbor-rc")
    owners = [*_field_owners(), ("2604", neighbor)]
    if planned:
        owners.append(("3388", _owner(planned, _SLOT)))
    coordinator, _allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners, planned, set()
    )

    assert result.unconfirmed and calls == [] and lock.pins[_SLOT] == _STALE_CODE
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_SLOT, "clear")] == "slot_owner_other_entry"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_clear_carrier_outlasts_sibling_still_shown_elsewhere(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carrier is kept while a slot sibling's code is still on the lock.

    Its confirmed clear is that sibling's release proof, so releasing the
    carrier first would strand the sibling once its code disappears.
    """
    owners = [*_field_owners(), ("6043", _owner("moved-booking", _SLOT))]
    _coordinator, allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners, None, set()
    )
    assert result.confirmed and calls == [_SLOT]
    lock.pins[_SLOT + 1] = "6043"

    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), set())
        assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert allocator._registry.code_for_identity("moved-booking") == "6043"

    del lock.pins[_SLOT + 1]
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), set())
    for identity in (_REMOVED, "moved-booking"):
        assert allocator._registry.code_for_identity(identity) is None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("sibling_active", [False, True])
async def test_relocated_carrier_still_proves_sibling_release(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sibling_active: bool
) -> None:
    """A carrier moved since its clear still proves its old slot's release.

    The sibling's code is shown elsewhere, or its stay is current again,
    while the carrier moves, so the carrier is held until the sibling is
    released from the cleared slot.
    """
    owners = [
        (_STALE_CODE, _owner(_REMOVED, _SLOT)),
        ("6043", _owner("moved-booking", _SLOT)),
    ]
    coordinator, allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners, None, set()
    )
    assert result.confirmed and calls == [_SLOT]
    lock.pins[_SLOT + 1] = "6043"
    await allocator.async_sweep(_observation(hass, lock), set())
    moved = _SLOT + 2
    assert (
        await async_relocate_owner_for_planned_set(
            coordinator, moved, _REMOVED, _set_properties(moved)
        )
        is None
    )
    assert allocator._registry.record_for_identity(_REMOVED).owners[0].slot == moved

    active = {"moved-booking"} if sibling_active else set()
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), active)
        assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert allocator._registry.code_for_identity("moved-booking") == "6043"

    del lock.pins[_SLOT + 1]
    for _ in range(4):
        await allocator.async_sweep(_observation(hass, lock), set())
    for identity in (_REMOVED, "moved-booking"):
        assert allocator._registry.code_for_identity(identity) is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_listed_ended_stay_does_not_keep_its_operator_code(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stay still listed after its buffered end no longer keeps the slot.

    The planner drops it, so its operator code alias is stale as well.
    """
    alias = f"listed-ended:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
    owners = [
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
        (_STALE_CODE, _owner(alias, _SLOT)),
    ]
    listed = SimpleNamespace(
        identity_key="listed-ended",
        eligible=True,
        checked_out=False,
        missing_count=0,
        fingerprint_history=set(),
        protected_active=False,
        buffered_end=datetime.now(UTC) - timedelta(hours=1),
    )
    action = SimpleNamespace(slot=_SLOT, identity_key=None, desired_id=None)
    coordinator, _store, _allocator, lock, entity_ids = await _setup(
        hass, tmp_path, owners
    )
    arguments = clear_owner_arguments(coordinator, action, {"listed-ended": listed})
    assert arguments["current_keys"] == frozenset()
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, **arguments
    )

    assert result.confirmed and calls == [_SLOT]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_cleared_slot_reused_for_same_code_releases_stale_booking(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A booking handed the cleared slot's old code shadows its stale owner.

    The stale owner already depends on the clear carried by its sibling.
    """
    owners = [
        (_STALE_CODE, _owner(_REMOVED, _SLOT)),
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
    ]
    _coordinator, allocator, lock, result, _calls = await _clear(
        hass, tmp_path, monkeypatch, owners, None, set()
    )
    assert result.confirmed
    await allocator.async_sweep(_observation(hass, lock), set())
    assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    await _hand_slot_to_next(allocator, _STALE_CODE)
    lock.pins[_SLOT] = _STALE_CODE

    for _ in range(4):
        await allocator.async_sweep(_observation(hass, lock), {_NEXT})

    registry = allocator._registry
    assert registry.code_for_identity(_REMOVED) is None
    assert registry.code_for_identity(_NEXT) == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fenced_next_guest_does_not_keep_old_clear_carrier(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guest set into the cleared slot under its own fence needs no proof."""
    owners = [
        (_STALE_CODE, _owner(_REMOVED, _SLOT)),
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
    ]
    _coordinator, allocator, lock, result, _calls = await _clear(
        hass, tmp_path, monkeypatch, owners, None, set()
    )
    assert result.confirmed
    await allocator.async_sweep(_observation(hass, lock), set())
    await _hand_slot_to_next(allocator, _NEXT_CODE)
    assert await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_NEXT,
        required_properties=_set_properties(_SLOT),
    )
    lock.pins[_SLOT] = _NEXT_CODE

    for _ in range(4):
        await allocator.async_sweep(_observation(hass, lock), {_NEXT})

    registry = allocator._registry
    assert registry.code_for_identity(_ENDED) is None
    assert registry.code_for_identity(_REMOVED) is None
    assert registry.code_for_identity(_NEXT) == _NEXT_CODE
