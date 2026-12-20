# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Expired slot resets racing changes made while their lock is awaited."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.event_overrides_helpers import shell_apply_clear

from tests.integration.test_stale_slot_clear import _KM_ENTRY_ID
from tests.integration.test_stale_slot_clear import _SLOT
from tests.integration.test_stale_slot_clear import _STALE_CODE
from tests.integration.test_stale_slot_clear import _owner
from tests.integration.test_stale_slot_clear import _reset_slot
from tests.integration.test_stale_slot_clear import _setup
from tests.integration.test_stale_slot_clear_guards import _expired


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unfenced_reset_left_pending_once_slot_leaves_range(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a fence, the slot is freed only while the reset still stands."""
    neighbor = replace(_owner("neighbor-booking", _SLOT), entry_id="neighbor-rc")
    coordinator, _store, _allocator, lock, ids = await _setup(
        hass, tmp_path, [(_STALE_CODE, neighbor)]
    )
    calls: list[int] = []
    reset = _reset_slot(hass, ids, lock, calls)

    async def reset_then_exclude(*args, **kwargs):
        """Reset the slot, then exclude it before the result is applied."""
        result = await reset(*args, **kwargs)
        entry = coordinator.config_entry
        excluded = [{"slot": _SLOT, "reason": "x"}]
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_EXCLUDED_SLOTS: excluded}
        )
        return result

    monkeypatch.setattr(overrides_module, "async_fire_clear_code", reset_then_exclude)
    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )

    assert calls == [_SLOT] and result.unconfirmed
    assert _SLOT in coordinator.event_overrides._pending_clear_slots


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_pin_written_while_awaiting_the_lock_is_still_reset(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty slot written before the lock is held is reset, not freed."""
    coordinator, lock, ids, calls = await _expired(hass, tmp_path, monkeypatch)
    hass.states.async_set(ids[f"text.code_slots:{_SLOT}.name"], "")
    hass.states.async_set(ids[f"text.code_slots:{_SLOT}.pin"], "")
    overrides = coordinator.event_overrides

    async with overrides._lock:
        task = asyncio.create_task(
            overrides._apply_clear(
                coordinator, _SLOT, preflight_read=True, expired=True
            )
        )
        await asyncio.sleep(0)
        hass.states.async_set(ids[f"text.code_slots:{_SLOT}.pin"], _STALE_CODE)
    result = await task

    assert calls == [_SLOT] and result.confirmed


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("change", ["lock", "pin"])
async def test_change_while_resolving_fence_leaves_slot_pending(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The reset is revalidated after the carrier's fence is resolved.

    Selecting another lock, or a PIN written back into the slot, leaves
    the clear pending for a retry.
    """
    coordinator, _lock, ids, calls = await _expired(hass, tmp_path, monkeypatch)
    resolve = shell_apply_clear.async_resolve_verified_clear_fence

    async def resolve_then_change(intent):
        """Resolve the fence, then change the lock or the slot."""
        resolved = await resolve(intent)
        if change == "pin":
            pin = ids[f"text.code_slots:{_SLOT}.pin"]
            hass.states.async_set(pin, _STALE_CODE)
            return resolved
        entry = coordinator.config_entry
        data = dict(entry.data)
        key = next(k for k, v in data.items() if v == _KM_ENTRY_ID)
        hass.config_entries.async_update_entry(entry, data={**data, key: "other-km"})
        return resolved

    monkeypatch.setattr(
        shell_apply_clear, "async_resolve_verified_clear_fence", resolve_then_change
    )
    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )

    assert calls == [_SLOT] and result.unconfirmed
    assert _SLOT in coordinator.event_overrides._pending_clear_slots
