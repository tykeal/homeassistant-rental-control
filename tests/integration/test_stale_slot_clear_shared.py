# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Release an ended booking's share of a code a live booking still holds."""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.event_overrides_helpers import shell_apply_clear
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
    on_fence=None,
):
    """Leave the live guest's code in a second slot bound to an ended booking.

    With ``fenced``, the ended booking holds the allocation fence written
    when that second slot was set for it. ``on_fence(lock, ids)`` runs
    once the clear's own fence is committed.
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
    if on_fence is not None:
        prepare = shell_apply_clear._prepare_clear_intent

        async def prepare_then(*args):
            """Commit the clear's fence, then change the lock."""
            intent = await prepare(*args)
            on_fence(lock, ids)
            return intent

        monkeypatch.setattr(shell_apply_clear, "_prepare_clear_intent", prepare_then)
    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _DUPLICATE,
        preflight_read=True,
        owner_identity_key=None,
        current_keys=frozenset({_LIVE}),
    )
    return coordinator, allocator, lock, result, calls


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("fenced", [False, True])
async def test_duplicate_of_live_code_in_ended_slot_is_cleared(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fenced: bool
) -> None:
    """The stale copy is cleared and its owner released; the guest keeps theirs."""
    _coordinator, allocator, lock, result, calls = await _duplicate(
        hass, tmp_path, monkeypatch, _STALE_CODE, fenced
    )

    assert result.confirmed and calls == [_DUPLICATE]
    await _sweep(hass, allocator, lock)

    assert _identities(allocator) == {_LIVE: _STALE_CODE, _ENDED: None}
    assert lock.pins == {_SLOT: _STALE_CODE}
    data = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE].loaded_result.data
    assert not [f for f in data["pending_fences"] if f["slot"] == _DUPLICATE]


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("live_slot_code", [None, "2604"])
async def test_live_code_not_shown_in_own_slot_keeps_duplicate(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_slot_code: str | None,
) -> None:
    """Unless the guest's own slot shows the code, the only copy is kept."""
    coordinator, allocator, lock, result, calls = await _duplicate(
        hass, tmp_path, monkeypatch, live_slot_code
    )

    assert result.unconfirmed and calls == []
    assert lock.pins[_DUPLICATE] == _STALE_CODE
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_DUPLICATE, "clear")] == "code_owner_current"
    await _sweep(hass, allocator, lock)
    assert _identities(allocator)[_ENDED] == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_duplicate_kept_when_live_copy_vanishes_before_reset(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The guest's last copy is never reset once their own slot loses it.

    The refusal is reported once, also across later attempts.
    """

    def drop_live_copy(lock, ids) -> None:
        """Empty the guest's own slot while the clear's fence commits."""
        del lock.pins[_SLOT]
        hass.states.async_set(ids[f"text.code_slots:{_SLOT}.pin"], "")

    coordinator, allocator, lock, result, calls = await _duplicate(
        hass, tmp_path, monkeypatch, _STALE_CODE, on_fence=drop_live_copy
    )

    assert not result.confirmed and calls == []
    assert lock.pins == {_DUPLICATE: _STALE_CODE}
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_DUPLICATE, "clear")] == "code_owner_current"
    assert _identities(allocator)[_ENDED] == _STALE_CODE
    await coordinator.event_overrides._apply_clear(
        coordinator,
        _DUPLICATE,
        preflight_read=True,
        owner_identity_key=None,
        current_keys=frozenset({_LIVE}),
    )
    assert caplog.text.count("(code_owner_current)") == 1
