# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
"""Support helpers for Keymaster service operations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from datetime import datetime
import logging
from typing import Any

from homeassistant.core import Event
from homeassistant.core import EventStateChangedData
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.util import dt

from .helpers import OperationResult
from .keymaster_operations import VerifiedOperationRejected


@dataclass(frozen=True, slots=True)
class KeymasterServiceDeps:
    """Runtime dependencies supplied by the util compatibility shell."""

    sleep: Callable[..., Awaitable[Any]]
    track_state_change: Callable[..., Callable[[], None]]
    confirmation_timeout: float
    create_notification: Callable[..., None]
    dismiss_notification: Callable[..., None]
    logger: logging.Logger
    apply_buffer: Callable[..., tuple[date | datetime, date | datetime]]
    ensure_datetime: Callable[..., datetime]
    trim_name: Callable[[str, int], str]
    is_cleared_text: Callable[[Any], bool]
    is_unreadable_text: Callable[[Any], bool]


@dataclass(frozen=True, slots=True)
class _WaitContext:
    """State listener inputs for a targeted confirmation wait."""

    hass: HomeAssistant
    entity_ids: list[str]
    action: Callable[..., None]
    matches: Callable[[], bool]
    has_bad_value: Callable[[], bool]
    wait: Callable[[], Any]
    timeout: float


def state_matches_expected(hass: HomeAssistant, entity_id: str, value: str) -> bool:
    """Return whether the entity currently reports the expected value."""
    state = hass.states.get(entity_id)
    return state is not None and isinstance(state.state, str) and state.state == value


state_matches_expected_name = state_matches_expected


def state_has_non_string_value(hass: HomeAssistant, entity_id: str) -> bool:
    """Return whether the entity exists with a non-HA state value."""
    state = hass.states.get(entity_id)
    return state is not None and not isinstance(state.state, str)


async def async_wait_for_expected_state(
    hass: HomeAssistant,
    entity_id: str,
    value: str,
    timeout: float,
    deps: KeymasterServiceDeps,
    *,
    intent=None,
) -> bool:
    """Wait briefly for one entity to report the expected state."""
    if intent is not None and not await intent.async_is_current():
        return False
    if state_matches_expected(hass, entity_id, value):
        return intent is None or await intent.async_is_current()
    if state_has_non_string_value(hass, entity_id):
        return False
    matched_event = asyncio.Event()

    @callback
    def _handle_state_change(event: Event[EventStateChangedData]) -> None:
        """Set the wait flag when the target entity reaches the expected value."""
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.state == value:
            matched_event.set()

    did_match = await _wait_for_match(
        _WaitContext(
            hass,
            [entity_id],
            _handle_state_change,
            lambda: state_matches_expected(hass, entity_id, value),
            lambda: state_has_non_string_value(hass, entity_id),
            matched_event.wait,
            timeout,
        ),
        deps,
    )
    return did_match and (intent is None or await intent.async_is_current())


async_wait_for_expected_name = async_wait_for_expected_state


def state_matches_expected_datetime(
    hass: HomeAssistant, entity_id: str, expected: datetime
) -> bool:
    """Return whether the entity state matches the expected datetime."""
    state = hass.states.get(entity_id)
    if state is None or not isinstance(state.state, str):
        return False
    parsed = dt.parse_datetime(state.state)
    return parsed is not None and dt.as_utc(parsed) == dt.as_utc(expected)


async def async_wait_for_expected_datetime(
    hass: HomeAssistant,
    entity_id: str,
    expected: datetime,
    timeout: float,
    deps: KeymasterServiceDeps,
    *,
    intent=None,
) -> bool:
    """Wait briefly for one datetime entity to match the expected value."""
    if intent is not None and not await intent.async_is_current():
        return False
    if state_matches_expected_datetime(hass, entity_id, expected):
        return intent is None or await intent.async_is_current()
    if state_has_non_string_value(hass, entity_id):
        return False
    matched_event = asyncio.Event()

    @callback
    def _handle_state_change(event: Event[EventStateChangedData]) -> None:
        """Set the wait flag when the target entity reaches the expected time."""
        new_state = event.data.get("new_state")
        if new_state is None or not isinstance(new_state.state, str):
            return
        parsed = dt.parse_datetime(new_state.state)
        if parsed is not None and dt.as_utc(parsed) == dt.as_utc(expected):
            matched_event.set()

    did_match = await _wait_for_match(
        _WaitContext(
            hass,
            [entity_id],
            _handle_state_change,
            lambda: state_matches_expected_datetime(hass, entity_id, expected),
            lambda: state_has_non_string_value(hass, entity_id),
            matched_event.wait,
            timeout,
        ),
        deps,
    )
    return did_match and (intent is None or await intent.async_is_current())


async def _wait_for_match(ctx: _WaitContext, deps: KeymasterServiceDeps) -> bool:
    """Register a targeted listener and wait for a matching state."""
    unsub = deps.track_state_change(ctx.hass, ctx.entity_ids, ctx.action)
    try:
        if ctx.matches():
            return True
        if ctx.has_bad_value():
            return False
        try:
            async with asyncio.timeout(ctx.timeout):
                await ctx.wait()
        except TimeoutError:
            return False
        return ctx.matches()
    finally:
        unsub()


def record_command_failure(
    coordinator, slot: int, kind: str, deps: KeymasterServiceDeps
) -> None:
    """Count one failed lock command and notify once retries run out."""
    if not coordinator.event_overrides.record_retry_failure(slot):
        return
    notification_id = f"rental_control_slot_{slot}_failure"
    if kind == "clear":
        notification_id = f"rental_control_slot_{slot}_clear_failure"
    deps.create_notification(
        coordinator.hass,
        f"Slot {slot} {kind.replace('_times', '')} command failed after repeated "
        f"retries. Manual intervention may be required.",
        title="Rental Control: Lock Command Failure",
        notification_id=notification_id,
    )


def operation_failure_result(
    coordinator, slot: int, kind: str, _exc: Exception, deps: KeymasterServiceDeps
) -> OperationResult:
    """Record a service operation failure and return its result."""
    capability = "reset" if kind == "clear" else "slot write"
    deps.logger.warning(
        "Selected Keymaster entry %s capability service dispatch failed "
        "(failure category service_operation_failed) for managed slot %d; the "
        "verified operation remains unconfirmed. Verify the physical slot and "
        "service availability, then retry.",
        capability,
        slot,
    )
    record_command_failure(coordinator, slot, kind, deps)
    return OperationResult(
        kind=kind,
        slot=slot,
        failed=True,
        error="service_operation_failed",
    )


def set_success_result(
    coordinator, slot: int, deps: KeymasterServiceDeps
) -> OperationResult:
    """Reset SET retries and dismiss a prior lock failure after confirmation."""
    was_escalated = coordinator.event_overrides._escalated.get(slot, False)
    coordinator.event_overrides.record_retry_success(slot)
    if was_escalated:
        deps.dismiss_notification(
            coordinator.hass,
            notification_id=f"rental_control_slot_{slot}_failure",
        )
    return OperationResult(kind="set", slot=slot, confirmed=True)


async def disable_slot(slot: int, intent) -> None:
    """Disable a Keymaster code slot before writing new data."""
    await intent.async_call(f"switch.code_slots:{slot}.enabled", "turn_off")


async def enable_date_range(slot: int, intent) -> None:
    """Enable date-range limits before writing date values."""
    await intent.async_call(
        f"switch.code_slots:{slot}.accesslimit_date_range_enabled",
        "turn_on",
    )


async def write_slot_payload(slot: int, payload, intent) -> None:
    """Write end, start, PIN, and name values for a slot."""
    event, window, slot_name = payload
    buffered_start, buffered_end = window
    await intent.async_call(
        f"datetime.code_slots:{slot}.accesslimit_date_range_end",
        "set_value",
        {"datetime": buffered_end},
    )
    await intent.async_call(
        f"datetime.code_slots:{slot}.accesslimit_date_range_start",
        "set_value",
        {"datetime": buffered_start},
    )
    await intent.async_call(
        f"text.code_slots:{slot}.pin",
        "set_value",
        {"value": event.extra_state_attributes["slot_code"]},
    )
    await intent.async_call(
        f"text.code_slots:{slot}.name",
        "set_value",
        {"value": slot_name},
    )


async def enable_slot(slot: int, intent) -> None:
    """Enable a Keymaster code slot after writes complete."""
    await intent.async_call(f"switch.code_slots:{slot}.enabled", "turn_on")


async def force_clear_text(slot: int, field: str, deps, intent) -> None:
    """Force-clear a readable lingering Keymaster slot ``name`` or ``pin``.

    Clearing the PIN text is Keymaster's own clear-PIN path: it records
    the slot's PIN as empty, so a lock that still reports the old code
    cannot be re-imported as the slot's PIN, and Keymaster keeps retrying
    the deletion at the lock for the now disabled slot.
    """
    try:
        await intent.async_call(
            f"text.code_slots:{slot}.{field}",
            "set_value",
            {"value": ""},
        )
    except asyncio.CancelledError:
        raise
    except VerifiedOperationRejected:
        raise
    except Exception:
        deps.logger.warning("Failed to clear the Keymaster %s for slot %d", field, slot)
