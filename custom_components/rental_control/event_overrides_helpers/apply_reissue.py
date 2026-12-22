# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Replace a protected reservation PIN without clearing its Keymaster slot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from ..allocator.reissue_holds import forced_release_hold_key
from ..allocator.singleton import get_allocator
from ..helpers import OperationResult
from ..keymaster_operations import VerifiedOperationRejected
from ..keymaster_operations import create_verified_operation_intent
from ..keymaster_operations import protected_registry_active
from ..keymaster_runtime import coordinator_lock_key
from ..keymaster_service_helpers import async_wait_for_expected_datetime
from ..keymaster_service_helpers import async_wait_for_expected_state
from ..keymaster_service_helpers import operation_failure_result
from ..keymaster_service_helpers import set_success_result
from ..keymaster_service_helpers import state_matches_expected
from ..keymaster_service_helpers import state_matches_expected_datetime
from .apply_guard import capture_reservation_guard
from .apply_guard import guarded_intent

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from ..keymaster_operation_models import VerifiedOperationIntent
    from ..keymaster_service_helpers import KeymasterServiceDeps
    from ..reconciliation import Reservation
    from .apply_guard import ReservationGuard


@dataclass(frozen=True, slots=True)
class _RotationSchedule:
    """Verified Keymaster controls for a reservation's buffered window."""

    switch: str
    dates: tuple[tuple[str, datetime], ...]

    @classmethod
    def for_reservation(cls, slot: int, reservation: Reservation) -> _RotationSchedule:
        """Address the slot's native date limits and buffered boundaries."""
        return cls(
            f"switch.code_slots:{slot}.accesslimit_date_range_enabled",
            (
                (
                    f"datetime.code_slots:{slot}.accesslimit_date_range_end",
                    reservation.buffered_end,
                ),
                (
                    f"datetime.code_slots:{slot}.accesslimit_date_range_start",
                    reservation.buffered_start,
                ),
            ),
        )

    def properties(self) -> tuple[str, ...]:
        """Provide capability keys that must be authorized before dispatch."""
        return (self.switch, *(key for key, _ in self.dates))

    def suppression(self, intent: VerifiedOperationIntent) -> dict[str, str]:
        """Map native addresses to their expected feedback."""
        return {
            intent.entity_id(self.switch): "on",
            **{intent.entity_id(key): value.isoformat() for key, value in self.dates},
        }

    def dates_match(self, intent: VerifiedOperationIntent) -> bool:
        """Check both confirmed date boundaries without changing either."""
        return all(
            state_matches_expected_datetime(intent.hass, intent.entity_id(key), value)
            for key, value in self.dates
        )

    def is_current(self, intent: VerifiedOperationIntent) -> bool:
        """Require complete buffered dates and date-range limiting enabled."""
        return self.dates_match(intent) and state_matches_expected(
            intent.hass, intent.entity_id(self.switch), "on"
        )

    async def restore(
        self,
        intent: VerifiedOperationIntent,
        can_write: Callable[[], bool],
        deps: KeymasterServiceDeps,
    ) -> bool:
        """Repair and confirm any window drift before the slot can activate."""
        for key, value in self.dates:
            entity_id = intent.entity_id(key)
            if not state_matches_expected_datetime(intent.hass, entity_id, value):
                await intent.async_call(
                    key, "set_value", {"datetime": value}, pre_dispatch_guard=can_write
                )
                if not await async_wait_for_expected_datetime(
                    intent.hass,
                    entity_id,
                    value,
                    deps.confirmation_timeout,
                    deps,
                    intent=intent,
                ):
                    return False
        return await _ensure_switch_on(
            intent, self.switch, lambda: can_write() and self.dates_match(intent), deps
        )


def _protected_rotation_codes(
    coordinator: Any, slot: int, identity: str
) -> tuple[str, str, str] | None:
    """Find a committed old-code hold for this exact reservation and slot."""
    if not protected_registry_active(coordinator.hass):
        return None
    allocator = get_allocator(coordinator.hass)
    lockname = coordinator_lock_key(coordinator)
    if allocator is None or lockname is None:
        return None
    hold_key = forced_release_hold_key(identity, coordinator._entry_id, lockname, slot)
    old_code = allocator._registry.code_for_identity(hold_key)
    new_code = allocator._registry.code_for_identity(identity)
    if old_code is None or new_code is None or old_code == new_code:
        return None
    return hold_key, old_code, new_code


async def apply_protected_rotation(
    overrides: Any, coordinator: Any, slot: int, reservation: Reservation
) -> OperationResult | None:
    """Write a committed rotation under the caller's slot lock, if applicable."""
    from ..util import _keymaster_deps

    identity = reservation.identity_key
    codes = _protected_rotation_codes(coordinator, slot, identity)
    if codes is None:
        return None
    hold_key, old_code, new_code = codes
    unconfirmed = OperationResult(kind="set", slot=slot, unconfirmed=True)
    if new_code != reservation.slot_code:
        return unconfirmed
    pin = f"text.code_slots:{slot}.pin"
    enabled = f"switch.code_slots:{slot}.enabled"
    schedule = _RotationSchedule.for_reservation(slot, reservation)
    guard = capture_reservation_guard(
        overrides,
        coordinator,
        slot,
        identity,
        include_code=True,
        echoes={
            "slot_code": new_code,
            "start_time": reservation.buffered_start,
            "end_time": reservation.buffered_end,
        },
    )
    intent = _rotation_intent(
        coordinator, slot, identity, (pin, enabled, *schedule.properties())
    )
    hold_intent = _rotation_intent(coordinator, slot, hold_key, (pin,))
    if intent is None or hold_intent is None:
        return unconfirmed
    guarded = guarded_intent(intent, guard)
    entity_id = intent.entity_id(pin)
    enabled_entity = intent.entity_id(enabled)
    hass = coordinator.hass
    deps = _keymaster_deps()

    def old_code_is_current() -> bool:
        """Check the held PIN at the last possible moment before dispatch."""
        return hold_intent.is_current() and coordinator._observed_pin(slot) == old_code

    def slot_ready() -> bool:
        """Confirm the slot is enabled with the booking's buffered limits."""
        return schedule.is_current(intent) and state_matches_expected(
            hass, enabled_entity, "on"
        )

    async with overrides._lock:
        overrides.suppress_state_changes(
            slot,
            {entity_id: new_code, enabled_entity: "on", **schedule.suppression(intent)},
        )
    try:
        if not await schedule.restore(
            guarded, old_code_is_current, deps
        ) or not await _ensure_switch_on(
            guarded,
            enabled,
            lambda: old_code_is_current() and schedule.is_current(intent),
            deps,
        ):
            return unconfirmed
        await guarded.async_call(
            pin,
            "set_value",
            {"value": new_code},
            pre_dispatch_guard=lambda: old_code_is_current() and slot_ready(),
        )
    except VerifiedOperationRejected:
        return unconfirmed
    except Exception as exc:
        return operation_failure_result(coordinator, slot, "set", exc, deps)

    if not await async_wait_for_expected_state(
        hass, entity_id, new_code, deps.confirmation_timeout, deps, intent=guarded
    ) or not await _publish_rotation(intent, guard, slot_ready):
        return unconfirmed
    return set_success_result(coordinator, slot, deps)


async def _publish_rotation(
    intent: VerifiedOperationIntent,
    guard: ReservationGuard,
    slot_ready: Callable[[], bool],
) -> bool:
    """Publish the new override fields only after current physical readback."""
    overrides, coordinator, slot = guard.overrides, guard.coordinator, guard.slot
    async with overrides._lock:
        if (
            not await intent.async_is_current()
            or not guard.is_current()
            or coordinator._observed_pin(slot) != guard.echoes["slot_code"]
            or not slot_ready()
        ):
            return False
        override = overrides._overrides.get(slot)
        if (
            override is not None
            and (updated := {**override, **guard.echoes}) != override
        ):
            overrides._advance_feedback_generation(slot)
            overrides._overrides[slot] = updated
        overrides._clear_slot_error(slot)
    return True


def _rotation_intent(
    coordinator: Any,
    slot: int,
    identity: str,
    properties: tuple[str, ...],
) -> VerifiedOperationIntent | None:
    """Bind one rotation owner to its exact verified slot capabilities."""
    return create_verified_operation_intent(
        coordinator.hass,
        coordinator._entry_id,
        slot=slot,
        owner_identity_key=identity,
        required_properties=properties,
    )


async def _ensure_switch_on(
    intent: VerifiedOperationIntent,
    enabled: str,
    can_write: Callable[[], bool],
    deps: KeymasterServiceDeps,
) -> bool:
    """Restore a verified switch and wait for its positive readback."""
    entity_id = intent.entity_id(enabled)
    if state_matches_expected(intent.hass, entity_id, "on"):
        return True
    await intent.async_call(enabled, "turn_on", pre_dispatch_guard=can_write)
    return await async_wait_for_expected_state(
        intent.hass, entity_id, "on", deps.confirmation_timeout, deps, intent=intent
    )
