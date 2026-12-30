# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
"""Keymaster service helpers for Rental Control."""

from __future__ import annotations

import asyncio

from homeassistant.components.button import DOMAIN as BUTTON
from homeassistant.components.text import DOMAIN as TEXT

from .helpers import OperationResult
from .keymaster_date_services import (
    _async_wait_for_expected_datetime as _async_wait_for_expected_datetime,
)
from .keymaster_date_services import async_fire_update_times as async_fire_update_times
from .keymaster_operations import VerifiedOperationIntent
from .keymaster_operations import VerifiedOperationRejected
from .keymaster_ownership_reports import clear_slot_ownership_mismatch
from .keymaster_ownership_reports import report_slot_ownership_mismatch
from .keymaster_runtime import coordinator_keymaster_runtime_enabled
from .keymaster_service_helpers import KeymasterServiceDeps
from .keymaster_service_helpers import (
    _require_legacy_address as _require_legacy_address,
)
from .keymaster_service_helpers import (
    async_wait_for_expected_name as _async_wait_for_expected_name,
)
from .keymaster_service_helpers import disable_slot as _disable_slot
from .keymaster_service_helpers import enable_date_range as _enable_date_range
from .keymaster_service_helpers import enable_slot as _enable_slot
from .keymaster_service_helpers import force_clear_text as _force_clear_text
from .keymaster_service_helpers import (
    operation_failure_result as _operation_failure_result,
)
from .keymaster_service_helpers import record_command_failure as _record_command_failure
from .keymaster_service_helpers import set_success_result as _set_success_result
from .keymaster_service_helpers import (
    state_has_non_string_value as _state_has_non_string_value,  # noqa: F401
)
from .keymaster_service_helpers import (
    state_matches_expected_datetime as _state_matches_expected_datetime,  # noqa: F401
)
from .keymaster_service_helpers import (
    state_matches_expected_name as _state_matches_expected_name,  # noqa: F401
)
from .keymaster_service_helpers import write_slot_payload as _write_slot_payload
from .keymaster_service_values import buffered_window as _buffered_window
from .keymaster_service_values import slot_display_name as _slot_display_name
from .keymaster_slot_operations import async_slot_operation


async def _async_fire_set_code_locked(
    coordinator,
    event,
    slot: int,
    deps: KeymasterServiceDeps,
    *,
    verified_intent: VerifiedOperationIntent | None = None,
) -> OperationResult:
    """Set codes into a slot."""
    deps.logger.debug("In async_fire_set_code - slot: %s", slot)
    deps.logger.debug("Slot: %s", slot)
    if not coordinator_keymaster_runtime_enabled(coordinator):
        return OperationResult(kind="set", slot=slot, unconfirmed=True)
    lockname: str = coordinator.lockname
    if verified_intent is None:
        try:
            _require_legacy_address(coordinator)
        except VerifiedOperationRejected:
            return OperationResult(kind="set", slot=slot, unconfirmed=True)
    if verified_intent is None and not lockname:
        return OperationResult(kind="set", slot=slot, unconfirmed=True)
    if verified_intent is not None:
        if verified_intent.slot != slot:
            return OperationResult(kind="set", slot=slot, unconfirmed=True)
        try:
            for property_key in (
                f"switch.code_slots:{slot}.enabled",
                f"switch.code_slots:{slot}.accesslimit_date_range_enabled",
                f"datetime.code_slots:{slot}.accesslimit_date_range_start",
                f"datetime.code_slots:{slot}.accesslimit_date_range_end",
                f"text.code_slots:{slot}.pin",
                f"text.code_slots:{slot}.name",
            ):
                verified_intent.entity_id(property_key)
        except VerifiedOperationRejected:
            return OperationResult(kind="set", slot=slot, unconfirmed=True)
    slot_name = _slot_display_name(coordinator, event, deps)
    expected_name = event.extra_state_attributes["slot_name"]
    if not coordinator.event_overrides.verify_slot_ownership(slot, expected_name):
        report_slot_ownership_mismatch(coordinator, slot, "set_code", deps.logger)
        return OperationResult(kind="set", slot=slot, unconfirmed=True)
    clear_slot_ownership_mismatch(coordinator, slot, "set_code")
    try:
        window = _buffered_window(coordinator, event, deps, sanitize_buffers=True)
    except TypeError, ValueError:
        return OperationResult(
            kind="set",
            slot=slot,
            failed=True,
            error="invalid_date_window",
        )
    try:
        await _disable_slot(coordinator, slot, lockname, deps, intent=verified_intent)
        await _enable_date_range(coordinator, slot, lockname, intent=verified_intent)
        await _write_slot_payload(
            coordinator,
            slot,
            lockname,
            (event, window, slot_name),
            deps,
            intent=verified_intent,
        )
        await _enable_slot(coordinator, slot, lockname, deps, intent=verified_intent)
    except VerifiedOperationRejected:
        return OperationResult(kind="set", slot=slot, unconfirmed=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return _operation_failure_result(coordinator, slot, "set", exc, deps)
    return await _confirm_set_result(
        coordinator,
        slot,
        lockname,
        slot_name,
        deps,
        intent=verified_intent,
    )


async def _confirm_set_result(
    coordinator,
    slot: int,
    lockname: str,
    slot_name: str,
    deps: KeymasterServiceDeps,
    *,
    intent: VerifiedOperationIntent | None = None,
) -> OperationResult:
    """Confirm a set-code operation by reading the expected name."""
    if intent is None:
        name_entity = f"{TEXT}.{lockname}_code_slot_{slot}_name"
    else:
        try:
            name_entity = intent.entity_id(f"text.code_slots:{slot}.name")
        except VerifiedOperationRejected:
            return OperationResult(kind="set", slot=slot, unconfirmed=True)
    if not await _async_wait_for_expected_name(
        coordinator.hass,
        name_entity,
        slot_name,
        deps.confirmation_timeout,
        deps,
        intent=intent,
    ):
        return OperationResult(kind="set", slot=slot, unconfirmed=True)
    return _set_success_result(coordinator, slot, deps)


async def _async_fire_clear_code_locked(
    coordinator,
    slot: int,
    expected_name: str | None,
    deps: KeymasterServiceDeps,
    *,
    verified_intent: VerifiedOperationIntent | None = None,
) -> OperationResult:
    """Fire a clear_code signal."""
    deps.logger.debug("In async_fire_clear_code - slot: %s", slot)
    if not coordinator_keymaster_runtime_enabled(coordinator):
        return OperationResult(kind="clear", slot=slot, unconfirmed=True)
    reset_entity = _clear_entity_targets(
        coordinator, slot, expected_name, deps, verified_intent
    )
    if reset_entity is None:
        return OperationResult(kind="clear", slot=slot, unconfirmed=True)
    hass = coordinator.hass

    reset_error: Exception | None = None
    try:
        if verified_intent is None:
            await hass.services.async_call(
                domain=BUTTON,
                service="press",
                target={"entity_id": reset_entity},
                blocking=True,
            )
        else:
            await verified_intent.async_call(
                f"button.code_slots:{slot}.reset",
                "press",
            )
    except VerifiedOperationRejected:
        return OperationResult(kind="clear", slot=slot, unconfirmed=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Still clear the name and PIN directly below, then report failure.
        reset_error = exc
    await deps.sleep(0.5)
    if verified_intent is not None and not await verified_intent.async_is_current(
        allow_native_empty_text=True
    ):
        if reset_error is not None:
            return _operation_failure_result(
                coordinator, slot, "clear", reset_error, deps
            )
        return OperationResult(kind="clear", slot=slot, unconfirmed=True)
    unconfirmed, lingering_name = await _classify_text_after_reset(
        coordinator, slot, "name", deps, intent=verified_intent
    )
    pin_unconfirmed, lingering_pin = await _classify_text_after_reset(
        coordinator, slot, "pin", deps, intent=verified_intent
    )
    if reset_error is not None:
        # Empty local text cannot prove a failed reset cleared the lock.
        return _operation_failure_result(coordinator, slot, "clear", reset_error, deps)
    if lingering_name or lingering_pin:
        # Each reset that leaves a value behind is one failed attempt.
        _record_command_failure(coordinator, slot, "clear", deps)
    return _finalize_clear_result(
        coordinator,
        slot,
        unconfirmed or pin_unconfirmed,
        lingering_name,
        lingering_pin,
        deps,
    )


def _clear_entity_targets(
    coordinator,
    slot: int,
    expected_name: str | None,
    deps: KeymasterServiceDeps,
    intent: VerifiedOperationIntent | None,
) -> str | None:
    """Resolve the exact reset entity before dispatch."""
    if intent is None:
        try:
            _require_legacy_address(coordinator)
        except VerifiedOperationRejected:
            return None
        if not coordinator.lockname:
            return None
        reset_entity = f"{BUTTON}.{coordinator.lockname}_code_slot_{slot}_reset"
    else:
        if intent.slot != slot:
            return None
        try:
            reset_entity = intent.entity_id(f"button.code_slots:{slot}.reset")
            intent.entity_id(f"text.code_slots:{slot}.name")
            intent.entity_id(f"text.code_slots:{slot}.pin")
        except VerifiedOperationRejected:
            return None
    if expected_name is not None:
        if not coordinator.event_overrides.verify_slot_ownership(slot, expected_name):
            report_slot_ownership_mismatch(coordinator, slot, "clear_code", deps.logger)
            return None
        clear_slot_ownership_mismatch(coordinator, slot, "clear_code")
    return reset_entity


async def _classify_text_after_reset(
    coordinator,
    slot: int,
    field: str,
    deps,
    *,
    intent: VerifiedOperationIntent | None = None,
) -> tuple[bool, bool]:
    """Return unconfirmed and lingering flags for a reset name or PIN.

    A readable value the reset left behind is cleared directly. Keymaster
    rebuilds a reset slot with no PIN and imports whatever code the lock
    still reports into it, so a reset alone can leave the PIN in place.
    Emptying that PIN makes Keymaster delete it from the lock, but only a
    later reset that leaves the PIN empty proves the lock no longer holds
    it, so a PIN the reset left behind always stays lingering, as does a
    name the direct clear could not remove.
    """
    if intent is None:
        entity_id = f"{TEXT}.{coordinator.lockname}_code_slot_{slot}_{field}"
    else:
        try:
            entity_id = intent.entity_id(f"text.code_slots:{slot}.{field}")
        except VerifiedOperationRejected:
            return True, False
    state = coordinator.hass.states.get(entity_id)
    if state is None or deps.is_unreadable_text(state.state):
        return True, False
    if deps.is_cleared_text(state.state):
        return False, False
    deps.logger.warning(
        "Slot %d %s persisted after reset; clearing it directly", slot, field
    )
    try:
        await _force_clear_text(
            coordinator, slot, field, entity_id, deps, intent=intent
        )
    except VerifiedOperationRejected:
        return True, False
    if field == "pin":
        return False, True
    state = coordinator.hass.states.get(entity_id)
    if state is None or deps.is_unreadable_text(state.state):
        return True, False
    return False, not deps.is_cleared_text(state.state)


def _finalize_clear_result(
    coordinator,
    slot: int,
    unconfirmed: bool,
    lingering_name: bool,
    lingering_pin: bool,
    deps,
) -> OperationResult:
    """Return the final clear result and update retry bookkeeping."""
    if lingering_name or lingering_pin:
        return OperationResult(
            kind="clear",
            slot=slot,
            unconfirmed=True,
            lingering_name=lingering_name,
            lingering_pin=lingering_pin,
        )
    if unconfirmed:
        return OperationResult(kind="clear", slot=slot, unconfirmed=True)
    was_escalated = coordinator.event_overrides._escalated.get(slot, False)
    coordinator.event_overrides.record_retry_success(slot)
    if was_escalated:
        deps.dismiss_notification(
            coordinator.hass,
            notification_id=f"rental_control_slot_{slot}_clear_failure",
        )
    return OperationResult(kind="clear", slot=slot, confirmed=True)


async def async_fire_set_code(
    coordinator,
    event,
    slot: int,
    deps: KeymasterServiceDeps,
    *,
    verified_intent: VerifiedOperationIntent | None = None,
) -> OperationResult:
    """Serialize a complete set service pipeline for a verified slot."""
    async with async_slot_operation(coordinator, slot):
        return await _async_fire_set_code_locked(
            coordinator, event, slot, deps, verified_intent=verified_intent
        )


async def async_fire_clear_code(
    coordinator,
    slot: int,
    expected_name: str | None,
    deps: KeymasterServiceDeps,
    *,
    verified_intent: VerifiedOperationIntent | None = None,
) -> OperationResult:
    """Serialize reset and all resulting name/PIN confirmations."""
    async with async_slot_operation(coordinator, slot):
        return await _async_fire_clear_code_locked(
            coordinator,
            slot,
            expected_name,
            deps,
            verified_intent=verified_intent,
        )
