# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Release an ended booking's share of a code a live booking still holds."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)

from tests.integration.test_stale_slot_clear import _SLOT
from tests.integration.test_stale_slot_clear import _STALE_CODE
from tests.integration.test_stale_slot_clear import _observation
from tests.integration.test_stale_slot_clear import _owner
from tests.integration.test_stale_slot_clear import _reset_slot
from tests.integration.test_stale_slot_clear import _setup
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID

_LIVE = "live-booking"
_ENDED = "ended-booking"
_DUPLICATE = _SLOT + 1


async def _sweep(hass, allocator, lock, times: int = 4) -> None:
    """Sweep the entry with only the live booking active."""
    for _ in range(times):
        await allocator.async_sweep(_observation(hass, lock), {_LIVE})


def _identities(allocator) -> dict[str, str | None]:
    """Return the code each booking still holds."""
    registry = allocator._registry
    return {key: registry.code_for_identity(key) for key in (_LIVE, _ENDED)}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_ended_booking_sharing_live_slot_is_released(
    hass, tmp_path: Path
) -> None:
    """Neither unfenced owner of the slot blocks releasing the ended one."""
    owners = [
        (_STALE_CODE, _owner(_LIVE, _SLOT)),
        (_STALE_CODE, _owner(_ENDED, _SLOT)),
    ]
    _coordinator, _store, allocator, lock, _ids = await _setup(hass, tmp_path, owners)

    await _sweep(hass, allocator, lock)

    assert _identities(allocator) == {_LIVE: _STALE_CODE, _ENDED: None}
    assert lock.pins[_SLOT] == _STALE_CODE


async def _duplicate(
    hass,
    tmp_path: Path,
    monkeypatch,
    live_slot_code: str | None,
    fenced: bool = False,
):
    """Leave the live guest's code in a second slot bound to an ended booking.

    With ``fenced``, the ended booking holds the allocation fence written
    when that second slot was set for it.
    """
    owners = [
        (_STALE_CODE, _owner(_LIVE, _SLOT)),
        (_STALE_CODE, _owner(_ENDED, _DUPLICATE)),
    ]
    coordinator, _store, allocator, lock, ids = await _setup(hass, tmp_path, owners)
    if live_slot_code is None:
        del lock.pins[_SLOT]
    else:
        lock.pins[_SLOT] = live_slot_code
    hass.states.async_set(ids[f"text.code_slots:{_SLOT}.pin"], live_slot_code or "")
    lock.pins[_DUPLICATE] = _STALE_CODE
    hass.states.async_set(ids[f"text.code_slots:{_DUPLICATE}.pin"], _STALE_CODE)
    if fenced:
        assert await async_prepare_verified_operation_intent(
            hass,
            _RC_ENTRY_ID,
            slot=_DUPLICATE,
            owner_identity_key=_ENDED,
            required_properties=(
                f"switch.code_slots:{_DUPLICATE}.enabled",
                f"text.code_slots:{_DUPLICATE}.pin",
                f"text.code_slots:{_DUPLICATE}.name",
            ),
        )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module, "async_fire_clear_code", _reset_slot(hass, ids, lock, calls)
    )
    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _DUPLICATE,
        preflight_read=True,
        expired=True,
    )
    return coordinator, allocator, lock, result, calls


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("fenced", [False, True])
async def test_duplicate_of_live_code_in_ended_slot_is_cleared(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fenced: bool,
) -> None:
    """The field case: an ended stay's slot shows the current guest's PIN.

    The stale copy is cleared once and its owner released; the guest
    keeps theirs, and later refreshes find nothing left to clear.
    """
    caplog.set_level(logging.INFO)
    coordinator, allocator, lock, result, calls = await _duplicate(
        hass, tmp_path, monkeypatch, _STALE_CODE, fenced
    )
    again = await coordinator.event_overrides._apply_clear(
        coordinator, _DUPLICATE, preflight_read=True, expired=True
    )

    assert result.confirmed and again.confirmed and calls == [_DUPLICATE]
    assert caplog.text.count(f"clearing expired slot {_DUPLICATE}") == 1
    await _sweep(hass, allocator, lock)

    assert _identities(allocator) == {_LIVE: _STALE_CODE, _ENDED: None}
    assert lock.pins == {_SLOT: _STALE_CODE}
    data = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE].loaded_result.data
    assert not [f for f in data["pending_fences"] if f["slot"] == _DUPLICATE]


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("live_slot_code", [None, "2604"])
async def test_expired_copy_is_cleared_even_when_it_is_the_only_one(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_slot_code: str | None,
) -> None:
    """The expired slot is cleared even if the guest's slot lacks the code.

    The plan writes the guest's code to their own slot; the expired copy
    keeps nothing.
    """
    coordinator, _allocator, lock, result, calls = await _duplicate(
        hass, tmp_path, monkeypatch, live_slot_code
    )

    assert result.confirmed and calls == [_DUPLICATE]
    assert _DUPLICATE not in lock.pins
    assert (_DUPLICATE, "clear") not in coordinator.event_overrides._set_refusals
