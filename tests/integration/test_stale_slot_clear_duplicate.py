# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear a stale copy of a current guest's PIN left under a past identity.

The current stay is planned to one slot, where the lock presents its PIN.
An owner recorded for an earlier fingerprint of the same stay is still
bound to a second slot that presents the same PIN, which the plan clears.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import fields
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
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
from custom_components.rental_control.keymaster_slot_operations import (
    async_keymaster_slot_operation,
)
from custom_components.rental_control.reconciliation import ActionKind
from custom_components.rental_control.reconciliation import DesiredPlan
from custom_components.rental_control.reconciliation import SlotAction

from tests.fixtures.keymaster_releases import KEYMASTER_BASELINE
from tests.fixtures.keymaster_releases import import_keymaster_release
from tests.fixtures.keymaster_releases import remove_imported_package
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
_DAY = timedelta(days=1)
_HOUR = timedelta(hours=1)
_LIVE = {"active": "on", "synced": "Synced", "in_use": True, "unreadable": False}
_BOTH = {_STAY: _PLANNED, _PAST: _PLANNED}
_OPEN = {"enabled_state": "on", "use_date_range_state": "off"}
_ENDED = {
    "accesslimit_date_range_enabled": True,
    "accesslimit_date_range_start": datetime.now(UTC) - 2 * _DAY,
    "accesslimit_date_range_end": datetime.now(UTC) - _HOUR,
}
_USED_UP = {"accesslimit_count_enabled": True, "accesslimit_count": 0}
_WEEKDAYS = {"accesslimit_day_of_week_enabled": True}


def _window(start: timedelta, end: timedelta) -> dict[str, str]:
    """Return an enabled slot's access window relative to now."""
    now = datetime.now(UTC)
    return {
        "enabled_state": "on",
        "use_date_range_state": "on",
        "start_state": (now + start).isoformat(),
        "end_state": (now + end).isoformat(),
    }


async def _layout(
    hass,
    tmp_path: Path,
    monkeypatch,
    planned_code: str | None,
    *,
    lone=False,
    access: dict[str, str] = _OPEN,
    live: dict[str, Any] | None = _LIVE,
):
    """Build the field layout; ``planned_code`` is what the stay's slot shows.

    With ``lone``, the past identity is the code's only owner. ``access``
    is the enabled switch and access window the stay's slot reads with;
    ``live`` the Keymaster sensor states it reports, if it has them.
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
    if live is not None and live.get("skip_pin_reads"):
        km_entry = hass.config_entries.async_get_entry(_KM_ENTRY_ID)
        hass.config_entries.async_update_entry(
            km_entry, data={**km_entry.data, "skip_pin_reads": True}
        )
        await hass.async_block_till_done()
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

    def read(slot: int):
        """Read a slot, with the stay's slot open as ``access`` says."""
        snapshot = lock.read(slot)
        if slot != _PLANNED or snapshot.pin_state is None:
            return snapshot
        return replace(snapshot, **access)

    coordinator._read_slot_snapshot = read
    if live is not None:
        _report_live(hass, live)
    read_live = {} if live is None or planned_code is None else live
    hass.states.async_set(
        ids[f"text.code_slots:{_PLANNED}.pin"],
        planned_code or "",
        {
            "in_use": read_live.get("in_use"),
            "pin_unreadable": read_live.get("unreadable"),
        },
        timestamp=_since(read_live),
    )
    _install_keymaster(hass, tmp_path, planned_code, read_live)
    calls: list[int] = []
    reset = _reset_slot(hass, ids, lock, calls)

    async def reset_live(coordinator: Any, slot: int, **kwargs: Any):
        """Reset the slot and, as Keymaster does, its live PIN."""
        result = await reset(coordinator, slot, **kwargs)
        if result.confirmed:
            kmlocks = hass.data["keymaster"]["coordinator"].kmlocks
            kmlocks[_KM_ENTRY_ID].code_slots[slot].pin = ""
        return result

    monkeypatch.setattr(overrides_module, "async_fire_clear_code", reset_live)
    return coordinator, store, allocator, lock, calls


def _install_keymaster(
    hass, tmp_path: Path, planned_code: str | None, live: dict[str, Any]
) -> None:
    """Publish both slots' live data through packaged Keymaster classes."""
    module_name = "custom_components.keymaster"
    import_keymaster_release(KEYMASTER_BASELINE, tmp_path / "keymaster", module_name)
    try:
        lock_module = import_module(f"{module_name}.lock")
        synced = import_module(f"{module_name}.const").Synced
    finally:
        remove_imported_package(module_name)
    kmlock = lock_module.KeymasterLock(
        lock_name="Selected lock",
        lock_entity_id="lock.selected_physical_lock",
        keymaster_config_entry_id=_KM_ENTRY_ID,
        code_slots={
            number: lock_module.KeymasterCodeSlot(number=number)
            for number in (_SLOT, _PLANNED)
        },
    )
    now = datetime.now(UTC)
    for number, values in (
        (
            _SLOT,
            {
                "pin": live.get("source_pin", _STALE_CODE),
                "last_code_set_at": now - live.get("source_age", 2 * _HOUR),
            },
        ),
        (
            _PLANNED,
            {
                "pin": live.get("live_pin", planned_code),
                "synced": synced(live.get("live_sync", "Synced")),
                "lock_in_use": True,
                "last_code_set_at": now - live.get("live_age", 2 * _HOUR),
                **live.get("live_window", {}),
            },
        ),
    ):
        code_slot = kmlock.code_slots[number]
        known = {item.name for item in fields(code_slot)}
        for name, value in {"synced": synced.SYNCED, **values}.items():
            assert name in known
            setattr(code_slot, name, value)
    kmlock.masked_code_slots = live.get("masked_slots", set())
    hass.data["keymaster"] = {
        "coordinator": SimpleNamespace(kmlocks={_KM_ENTRY_ID: kmlock})
    }


def _report_live(hass, live: dict[str, Any]) -> None:
    """Register the stay's slot's Keymaster active and sync sensors."""
    km_entry = hass.config_entries.async_get_entry(_KM_ENTRY_ID)
    lock = er.async_get(hass).async_get_or_create(
        "lock",
        live.get("platform", "zwave_js"),
        "physical-lock",
        suggested_object_id="selected_physical_lock",
    )
    assert lock.entity_id == km_entry.data["lock_entity_id"]
    for domain, name in (("binary_sensor", "active"), ("sensor", "synced")):
        key = f"{domain}.code_slots:{_PLANNED}.{name}"
        entry = er.async_get(hass).async_get_or_create(
            domain,
            "keymaster",
            f"{_KM_ENTRY_ID}_{slugify(key)}",
            config_entry=km_entry,
        )
        hass.states.async_set(entry.entity_id, live[name], timestamp=_since(live))


def _since(live: dict[str, Any]) -> float:
    """Return when the slot's Keymaster states last changed."""
    age: timedelta = live.get("age", 2 * _HOUR)
    return (datetime.now(UTC) - age).timestamp()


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


def _stay(key: str, start: datetime, history: set[str]) -> SimpleNamespace:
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


def _plan(selected: dict[str, int], *writes: int) -> SimpleNamespace:
    """Return a plan selecting ``selected`` that rewrites ``writes``."""
    actions = [SimpleNamespace(slot=slot, kind=ActionKind.SET) for slot in writes]
    actions.append(SimpleNamespace(slot=_PLANNED - 1, kind=ActionKind.NOOP))
    return SimpleNamespace(selected=selected, actions=actions)


def test_clear_arguments_trace_past_identities_to_the_planned_slot() -> None:
    """A stay in progress maps every identity it had to its planned slot."""
    now = datetime.now(UTC)
    stays = {
        _STAY: _stay(_STAY, now - timedelta(days=1), {_PAST}),
        _FUTURE: _stay(_FUTURE, now + timedelta(days=5), set()),
    }
    coordinator = SimpleNamespace(get_persisted_slot_mappings=dict)
    action = SimpleNamespace(slot=_SLOT, identity_key=None, desired_id=None)
    selected = {_STAY: _PLANNED, _FUTURE: _SLOT + 3}

    arguments = clear_owner_arguments(coordinator, action, stays, _plan(selected))

    assert arguments["current_slots"] == _BOTH
    assert clear_owner_arguments(coordinator, action, stays)["current_slots"] == {}
    rewritten = _plan(selected, _PLANNED)
    assert not clear_owner_arguments(coordinator, action, stays, rewritten)[
        "current_slots"
    ]


def test_contested_past_identity_maps_to_no_slot() -> None:
    """A fingerprint two stays in progress claim proves no slot for either."""
    now = datetime.now(UTC) - timedelta(days=1)
    stays = {
        _STAY: _stay(_STAY, now, {_PAST}),
        "other-stay": _stay("other-stay", now, {_PAST}),
    }
    coordinator = SimpleNamespace(get_persisted_slot_mappings=dict)
    action = SimpleNamespace(slot=_SLOT, identity_key=None, desired_id=None)

    arguments = clear_owner_arguments(
        coordinator, action, stays, _plan({_STAY: _PLANNED})
    )

    assert arguments["current_slots"] == {_STAY: _PLANNED}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_past_identity_duplicate_is_cleared_once(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale copy is cleared; the stay's own slot and access are kept."""
    coordinator, store, allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE, access=_window(-_DAY, _DAY)
    )

    result = await _clear(coordinator, _BOTH)
    again = await _clear(coordinator, _BOTH)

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
async def test_applied_plan_clears_the_duplicate_once(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two refreshes apply the plan: one reset, the stay's slot untouched."""
    coordinator, _store, _allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE
    )
    stays = {_STAY: _stay(_STAY, datetime.now(UTC) - _DAY, {_PAST})}
    for cycle in range(2):
        plan = DesiredPlan(
            plan_id=f"cycle-{cycle}",
            generated_at=datetime.now(UTC),
            selected={_STAY: _PLANNED},
            actions=[
                SlotAction(kind=ActionKind.CLEAR, slot=_SLOT, preflight_read=True),
                SlotAction(kind=ActionKind.NOOP, slot=_PLANNED, identity_key=_STAY),
            ],
        )
        await coordinator.event_overrides.async_apply_plan(coordinator, plan, stays)

    assert calls == [_SLOT]
    assert lock.pins == {_PLANNED: _STALE_CODE}
    assert (_SLOT, "clear") not in coordinator.event_overrides._set_refusals


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("planned_code", "unreadable", "slots", "access", "live"),
    [
        (None, False, _BOTH, _OPEN, _LIVE),
        ("2604", False, _BOTH, _OPEN, _LIVE),
        (_STALE_CODE, True, _BOTH, _OPEN, _LIVE),
        (_STALE_CODE, False, {_STAY: _SLOT, _PAST: _SLOT}, _OPEN, _LIVE),
        (_STALE_CODE, False, {}, _OPEN, _LIVE),
        (
            _STALE_CODE,
            False,
            _BOTH,
            {**_OPEN, "enabled_state": "off"},
            _LIVE,
        ),
        (
            _STALE_CODE,
            False,
            _BOTH,
            _window(timedelta(days=-3), timedelta(hours=-1)),
            _LIVE,
        ),
        (
            _STALE_CODE,
            False,
            _BOTH,
            {"enabled_state": "on"},
            _LIVE,
        ),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "active": "off"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "synced": "Adding"}),
        (_STALE_CODE, False, _BOTH, _OPEN, None),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "unreadable": True}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "in_use": None}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "masked_slots": {_PLANNED}}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "age": timedelta(seconds=30)}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "skip_pin_reads": True}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "platform": "zha"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "platform": "mqtt"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_sync": "Deleting"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_pin": "2604"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_age": timedelta(0)}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "masked_slots": None}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_window": _ENDED}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_window": _USED_UP}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "live_window": _WEEKDAYS}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "source_pin": "2604"}),
        (_STALE_CODE, False, _BOTH, _OPEN, {**_LIVE, "source_age": timedelta(0)}),
    ],
    ids=[
        "absent",
        "other_pin",
        "unreadable",
        "planned_here",
        "unplanned",
        "disabled",
        "expired",
        "window_unknown",
        "inactive",
        "unsynced",
        "no_live_sensors",
        "masked",
        "occupancy_unconfirmed",
        "flagged_masked",
        "just_written",
        "pin_reads_skipped",
        "zigbee_cached_pin",
        "zigbee2mqtt_cached_pin",
        "keymaster_deleting",
        "keymaster_new_pin",
        "keymaster_just_set",
        "mask_data_unknown",
        "keymaster_window_ended",
        "keymaster_uses_exhausted",
        "keymaster_weekday_limit",
        "source_rewritten",
        "source_just_set",
    ],
)
async def test_unproven_duplicate_is_kept(
    hass,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    planned_code: str | None,
    unreadable: bool,
    slots: dict[str, int],
    access: dict[str, str],
    live: dict[str, Any] | None,
) -> None:
    """Without the PIN live in the stay's other planned slot, nothing moves."""
    coordinator, store, allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, planned_code, access=access, live=live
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
async def test_duplicate_waits_while_planned_slot_is_in_use(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operation in progress on the planned slot defers the clear."""
    coordinator, _store, _allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE
    )

    async with async_keymaster_slot_operation(hass, _KM_ENTRY_ID, _PLANNED):
        held = await _clear(coordinator, _BOTH)
    result = await _clear(coordinator, _BOTH)

    assert held.unconfirmed
    assert result.confirmed and calls == [_SLOT]
    assert lock.pins[_PLANNED] == _STALE_CODE


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_duplicate_kept_while_planned_slot_reset_is_pending(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A durable reset fence on the planned slot keeps the stale copy."""
    coordinator, _store, _allocator, lock, calls = await _layout(
        hass, tmp_path, monkeypatch, _STALE_CODE
    )
    assert await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_PLANNED,
        owner_identity_key=_STAY,
        required_properties=(f"text.code_slots:{_PLANNED}.pin",),
        fence_type="pending_clear",
    )

    result = await _clear(coordinator, _BOTH)

    assert result.unconfirmed and calls == []
    assert lock.pins[_SLOT] == _STALE_CODE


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

    result = await _clear(coordinator, _BOTH)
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
