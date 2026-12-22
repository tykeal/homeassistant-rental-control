# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Replace a protected reservation PIN without clearing its Keymaster slot."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from ..allocator.reissue_holds import forced_release_hold_key
from ..allocator.singleton import get_allocator
from ..helpers import OperationResult
from ..keymaster_operations import VerifiedOperationRejected
from ..keymaster_operations import create_verified_operation_intent
from ..keymaster_operations import protected_registry_active
from ..keymaster_runtime import coordinator_lock_key
from ..keymaster_service_helpers import async_wait_for_expected_state
from ..keymaster_service_helpers import operation_failure_result
from ..keymaster_service_helpers import set_success_result
from ..keymaster_service_helpers import state_matches_expected
from .apply_guard import capture_reservation_guard
from .apply_guard import guarded_intent

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..keymaster_operation_models import VerifiedOperationIntent
    from ..keymaster_service_helpers import KeymasterServiceDeps
    from ..reconciliation import Reservation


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
    guard = capture_reservation_guard(
        overrides,
        coordinator,
        slot,
        identity,
        include_code=True,
        echoes={"slot_code": new_code},
    )
    intent = _rotation_intent(coordinator, slot, identity, (pin, enabled))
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

    async with overrides._lock:
        overrides.suppress_state_changes(
            slot, {entity_id: new_code, enabled_entity: "on"}
        )
    try:
        if not await _ensure_rotation_enabled(
            guarded, enabled, old_code_is_current, deps
        ):
            return unconfirmed
        await guarded.async_call(
            pin,
            "set_value",
            {"value": new_code},
            pre_dispatch_guard=lambda: (
                old_code_is_current()
                and state_matches_expected(hass, enabled_entity, "on")
            ),
        )
    except VerifiedOperationRejected:
        return unconfirmed
    except Exception as exc:
        return operation_failure_result(coordinator, slot, "set", exc, deps)

    if not await async_wait_for_expected_state(
        hass,
        entity_id,
        new_code,
        deps.confirmation_timeout,
        deps,
        intent=guarded,
    ):
        return unconfirmed
    async with overrides._lock:
        if (
            not await intent.async_is_current()
            or not guard.is_current()
            or coordinator._observed_pin(slot) != new_code
            or not state_matches_expected(hass, enabled_entity, "on")
        ):
            return unconfirmed
        override = overrides._overrides.get(slot)
        if override is not None and override.get("slot_code") != new_code:
            overrides._advance_feedback_generation(slot)
            overrides._overrides[slot] = {**override, "slot_code": new_code}
        overrides._clear_slot_error(slot)
    return set_success_result(coordinator, slot, deps)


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


async def _ensure_rotation_enabled(
    intent: VerifiedOperationIntent,
    enabled: str,
    old_code_is_current: Callable[[], bool],
    deps: KeymasterServiceDeps,
) -> bool:
    """Activate first so a failed enable leaves the old PIN available for retry."""
    entity_id = intent.entity_id(enabled)
    if state_matches_expected(intent.hass, entity_id, "on"):
        return True
    await intent.async_call(enabled, "turn_on", pre_dispatch_guard=old_code_is_current)
    return await async_wait_for_expected_state(
        intent.hass, entity_id, "on", deps.confirmation_timeout, deps, intent=intent
    )
