# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Owner release after clearing a slot planned for no reservation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.rental_control import event_overrides as overrides_module
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_mutation import (
    async_commit_staged_registry,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.const import CONF_START_SLOT
from custom_components.rental_control.event_overrides_helpers import shell_apply_clear
from custom_components.rental_control.event_overrides_helpers.shell_apply_clear import (
    clear_owner_arguments,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_owner_relocation import (
    async_relocate_owner_for_planned_set,
)
from custom_components.rental_control.keymaster_stale_clear import expired_slot_reset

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


async def _clear(hass, tmp_path: Path, monkeypatch, owners):
    """Clear expired slot 16; return result and resets."""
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
        expired=True,
    )
    return coordinator, allocator, lock, result, calls


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_clear_carrier_outlasts_sibling_still_shown_elsewhere(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carrier is kept while a slot sibling's code is still on the lock.

    Its confirmed clear is that sibling's release proof, so releasing the
    carrier first would strand the sibling once its code disappears.
    """
    owners = [*_field_owners(), ("6043", _owner("shifted-booking", _SLOT))]
    _coordinator, allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners
    )
    assert result.confirmed and calls == [_SLOT]
    lock.pins[_SLOT + 1] = "6043"

    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), set())
        assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert allocator._registry.code_for_identity("shifted-booking") == "6043"

    del lock.pins[_SLOT + 1]
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), set())
    for identity in (_REMOVED, "shifted-booking"):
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
        ("6043", _owner("shifted-booking", _SLOT)),
    ]
    coordinator, allocator, lock, result, calls = await _clear(
        hass, tmp_path, monkeypatch, owners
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

    active = {"shifted-booking"} if sibling_active else set()
    for _ in range(3):
        await allocator.async_sweep(_observation(hass, lock), active)
        assert allocator._registry.code_for_identity(_REMOVED) == _STALE_CODE
    assert allocator._registry.code_for_identity("shifted-booking") == "6043"

    del lock.pins[_SLOT + 1]
    for _ in range(4):
        await allocator.async_sweep(_observation(hass, lock), set())
    for identity in (_REMOVED, "shifted-booking"):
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
    assert arguments["expired"] is True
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
        hass, tmp_path, monkeypatch, owners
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
        hass, tmp_path, monkeypatch, owners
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


async def _expired(hass, tmp_path: Path, monkeypatch):
    """Set up expired slot 16 with a recording reset; return its parts."""
    coordinator, _store, _allocator, lock, entity_ids = await _setup(
        hass, tmp_path, _field_owners()
    )
    calls: list[int] = []
    monkeypatch.setattr(
        overrides_module,
        "async_fire_clear_code",
        _reset_slot(hass, entity_ids, lock, calls),
    )
    return coordinator, lock, entity_ids, calls


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    "change",
    [
        {CONF_EXCLUDED_SLOTS: [{"slot": _SLOT, "reason": "x"}]},
        # The options flow saves a new range before the coordinator loads it.
        {CONF_START_SLOT: _SLOT + 1},
    ],
)
async def test_slot_excluded_while_the_clear_is_fenced_is_not_reset(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict
) -> None:
    """The managed range is rechecked right before the reset is sent."""
    coordinator, lock, _ids, calls = await _expired(hass, tmp_path, monkeypatch)
    prepare = shell_apply_clear._expired_clear_intent

    async def exclude_then(*args):
        """Take the slot out of the range while the clear's fence is prepared."""
        intent = await prepare(*args)
        entry = coordinator.config_entry
        hass.config_entries.async_update_entry(entry, data={**entry.data, **change})
        return intent

    monkeypatch.setattr(shell_apply_clear, "_expired_clear_intent", exclude_then)
    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )

    assert result.unconfirmed and calls == [] and lock.pins[_SLOT] == _STALE_CODE
    refusals = coordinator.event_overrides._set_refusals
    assert refusals[(_SLOT, "clear")] == "target_unmanaged"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_misaddressed_reset_entity_is_never_pressed(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reset entity no longer this slot's own is not addressed."""
    coordinator, lock, ids, calls = await _expired(hass, tmp_path, monkeypatch)
    er.async_get(hass).async_update_entity(
        ids[f"button.code_slots:{_SLOT}.reset"],
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    assert expired_slot_reset(coordinator, _SLOT) is None
    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )

    assert result.unconfirmed and calls == [] and lock.pins[_SLOT] == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("observable", "lingering"), [(True, False), (False, False), (False, True)]
)
async def test_expired_reset_through_the_real_dispatcher(
    hass, tmp_path: Path, observable: bool, lingering: bool
) -> None:
    """The reset is confirmed only from an observable empty name and PIN.

    No owner of this entry is bound to the slot, so no fence carries it.
    """
    neighbor = replace(_owner("neighbor-booking", _SLOT), entry_id="neighbor-rc")
    coordinator, _store, _allocator, _lock, ids = await _setup(
        hass, tmp_path, [(_STALE_CODE, neighbor)]
    )
    pressed: list[str] = []

    async def press(call) -> None:
        """Empty the slot like Keymaster's reset, maybe leaving it unread."""
        pressed.append(call.data["entity_id"])
        if not lingering:
            hass.states.async_set(ids[f"text.code_slots:{_SLOT}.name"], "")
        attributes = {} if observable or lingering else {"restored": True}
        hass.states.async_set(ids[f"text.code_slots:{_SLOT}.pin"], "", attributes)

    async def set_value(call) -> None:
        """Clear the lingering name; the PIN turns unreadable meanwhile."""
        hass.states.async_set(call.data["entity_id"], call.data["value"])
        pin = ids[f"text.code_slots:{_SLOT}.pin"]
        hass.states.async_set(pin, "", {"restored": True})

    hass.services.async_register("button", "press", press)
    hass.services.async_register("text", "set_value", set_value)

    result = await coordinator.event_overrides._apply_clear(
        coordinator, _SLOT, preflight_read=True, expired=True
    )

    assert pressed == [ids[f"button.code_slots:{_SLOT}.reset"]]
    assert result.confirmed is observable


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reset_is_not_sent_once_another_lock_is_selected(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting another lock mid-clear stops the reset on the old one."""
    coordinator, lock, _ids, calls = await _expired(hass, tmp_path, monkeypatch)
    reset = expired_slot_reset(coordinator, _SLOT)
    assert reset is not None and reset.is_current()
    entry = coordinator.config_entry
    data = dict(entry.data)
    key = next(k for k, v in data.items() if v == _KM_ENTRY_ID)
    hass.config_entries.async_update_entry(entry, data={**data, key: "other-km"})

    assert not reset.is_current()
    assert expired_slot_reset(coordinator, _SLOT) is None
    assert calls == [] and lock.pins[_SLOT] == _STALE_CODE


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
