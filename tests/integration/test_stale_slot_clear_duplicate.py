# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear a stale copy of a current guest's PIN left under a past identity.

The current stay is planned to one slot, where the lock presents its PIN.
An owner recorded for an earlier fingerprint of the same stay is still
bound to a second slot that presents the same PIN, which the plan clears.
"""

from __future__ import annotations

from copy import deepcopy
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

from tests.integration.test_stale_slot_clear import _FUTURE
from tests.integration.test_stale_slot_clear import _KM_ENTRY_ID
from tests.integration.test_stale_slot_clear import _RC_ENTRY_ID
from tests.integration.test_stale_slot_clear import _SLOT
from tests.integration.test_stale_slot_clear import _STALE_CODE
from tests.integration.test_stale_slot_clear import _observation
from tests.integration.test_stale_slot_clear import _owner
from tests.integration.test_stale_slot_clear import _reset_slot
from tests.integration.test_stale_slot_clear import _setup

_STAY = "current-stay"
_PAST = "current-stay-past"
_PLANNED = _SLOT + 2
_ALIAS = f"{_PAST}:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_PLANNED}"
_OWN_CODE = "6043"


async def _layout(
    hass, tmp_path: Path, monkeypatch, planned_code: str | None, *, lone=False
):
    """Build the field layout; ``planned_code`` is what the stay's slot shows.

    With ``lone``, the past identity is the code's only owner.
    """
    owners = [
        (_STALE_CODE, _owner(_PAST, _SLOT)),
        (_STALE_CODE, _owner(_ALIAS, _PLANNED)),
        (_STALE_CODE, _owner(_FUTURE, _SLOT)),
        (_OWN_CODE, _owner(_STAY, _PLANNED, observed=False)),
        ("7395", _owner("overflow-booking", _SLOT, observed=False)),
    ]
    if lone:
        owners = [owners[0], owners[3]]
    coordinator, store, allocator, lock, ids = await _setup(hass, tmp_path, owners)
    assert await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_PAST,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    if planned_code is not None:
        lock.pins[_PLANNED] = planned_code
    hass.states.async_set(ids[f"text.code_slots:{_PLANNED}.pin"], planned_code or "")
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module, "async_fire_clear_code", _reset_slot(hass, ids, lock, calls)
    )
    return coordinator, store, allocator, lock, calls


async def _clear(coordinator, slots: dict[str, int]):
    """Apply the plan's clear of the slot with the stay's planned slots."""
    return await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        preflight_read=True,
        owner_identity_key=_FUTURE,
        current_keys=frozenset({_STAY, _PAST}),
        current_slots=slots,
    )


def test_clear_arguments_trace_past_identities_to_the_planned_slot() -> None:
    """A stay in progress maps every identity it had to its planned slot."""
    now = datetime.now(UTC)

    def stay(key: str, start: datetime, history: set[str]) -> SimpleNamespace:
        """Return a listed stay starting at ``start``."""
        return SimpleNamespace(
            identity_key=key,
            eligible=True,
            checked_out=False,
            missing_count=0,
            fingerprint_history=history,
            protected_active=False,
            buffered_start=start,
            buffered_end=start + timedelta(days=3),
        )

    stays = {
        _STAY: stay(_STAY, now - timedelta(days=1), {_PAST}),
        _FUTURE: stay(_FUTURE, now + timedelta(days=5), set()),
    }
    coordinator = SimpleNamespace(get_persisted_slot_mappings=dict)
    action = SimpleNamespace(slot=_SLOT, identity_key=None, desired_id=None)

    arguments = clear_owner_arguments(
        coordinator, action, stays, {_STAY: _PLANNED, _FUTURE: _SLOT + 3}
    )

    assert arguments["current_slots"] == {_STAY: _PLANNED, _PAST: _PLANNED}
    assert clear_owner_arguments(coordinator, action, stays)["current_slots"] == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_past_identity_duplicate_is_cleared_once(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale copy is cleared; the stay's own slot and access are kept."""
    coordinator, store, allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE
    )

    result = await _clear(coordinator, {_STAY: _PLANNED, _PAST: _PLANNED})
    again = await _clear(coordinator, {_STAY: _PLANNED, _PAST: _PLANNED})

    assert result.confirmed and again.confirmed and calls == [_SLOT]
    assert lock.pins == {_PLANNED: _STALE_CODE}
    assert (_SLOT, "clear") not in coordinator.event_overrides._set_refusals
    for _ in range(4):
        await allocator.async_sweep(_observation(hass, lock), {_STAY, _FUTURE})
    registry = allocator._registry
    assert registry.code_for_identity(_PAST) is None
    assert registry.code_for_identity(_ALIAS) == _STALE_CODE
    assert registry.code_for_identity(_STAY) == _OWN_CODE
    assert lock.pins == {_PLANNED: _STALE_CODE}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("planned_code", "unreadable", "slots"),
    [
        (None, False, {_STAY: _PLANNED, _PAST: _PLANNED}),
        ("2604", False, {_STAY: _PLANNED, _PAST: _PLANNED}),
        (_STALE_CODE, True, {_STAY: _PLANNED, _PAST: _PLANNED}),
        (_STALE_CODE, False, {_STAY: _SLOT, _PAST: _SLOT}),
        (_STALE_CODE, False, {}),
    ],
    ids=["absent", "other_pin", "unreadable", "planned_here", "unplanned"],
)
async def test_unproven_duplicate_is_kept(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    planned_code: str | None,
    unreadable: bool,
    slots: dict[str, int],
) -> None:
    """Without the PIN read in the stay's other planned slot, nothing moves."""
    coordinator, store, allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, planned_code
    )
    if unreadable:
        lock.unreadable.add(_PLANNED)
    before = store.loaded_result.data["pending_fences"]

    result = await _clear(coordinator, slots)

    assert result.unconfirmed and calls == []
    assert lock.pins[_SLOT] == _STALE_CODE
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_SLOT, "clear")] == "code_owner_current"
    assert store.loaded_result.data["pending_fences"] == before
    assert allocator._registry.code_for_identity(_PAST) == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_lone_past_owner_keeps_code_reserved_until_covered(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code stays reserved while only the cleared owner holds it.

    Once the stay's own slot records it, the stale owner is released.
    """
    coordinator, _store, allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE, lone=True
    )

    result = await _clear(coordinator, {_STAY: _PLANNED, _PAST: _PLANNED})
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), {_STAY})

    assert result.confirmed and calls == [_SLOT]
    assert allocator._registry.code_for_identity(_PAST) == _STALE_CODE
    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    staged._registry.add_owner(
        _STALE_CODE,
        len(_STALE_CODE),
        _owner(_ALIAS, _PLANNED),
        staged.code_ref(_STALE_CODE),
        datetime.now(UTC).isoformat(),
    )
    added = await async_commit_staged_registry(allocator, baseline, staged)
    assert added.state is ProtectionLoadState.VALID_V2
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), {_STAY})
    assert allocator._registry.code_for_identity(_PAST) is None
    assert allocator._registry.code_for_identity(_ALIAS) == _STALE_CODE
    assert lock.pins == {_PLANNED: _STALE_CODE}
