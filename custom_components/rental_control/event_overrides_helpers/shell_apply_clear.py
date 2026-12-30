# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verified and legacy clear application helpers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..keymaster_operations import async_resolve_verified_clear_fence
from ..keymaster_operations import persisted_owner_identity_for_slot
from ..keymaster_operations import prepare_verified_intent
from ..keymaster_operations import protected_registry_active
from ..keymaster_operations import verified_lifecycle_active
from ..keymaster_slot_operations import async_slot_operation
from ..keymaster_stale_clear import RESET_PROPERTIES
from ..keymaster_stale_clear import expired_clear_carrier
from ..keymaster_stale_clear import expired_slot_reset
from ..keymaster_stale_clear import in_managed_range
from ..keymaster_stale_clear import rc_entry_id_of
from .apply_clear import decide_clear_result_mutation
from .apply_guard import capture_reservation_guard
from .apply_guard import clear_confirmation_intent
from .apply_guard import guarded_intent
from .set_refusals import report_intent_refusal
from .set_refusals import report_set_refusal


def clear_owner_arguments(
    coordinator: Any, action: Any, res_by_key: dict[str, Any]
) -> dict[str, Any]:
    """Name the clear's owner; a clear no reservation is planned for expired.

    The plan clears such a slot because no current or upcoming
    reservation of the entry stands for it, so it is reset
    unconditionally (see ``keymaster_stale_clear``).
    """
    desired = action.identity_key or action.desired_id
    if desired:
        return {"owner_identity_key": desired}
    return {
        "owner_identity_key": persisted_owner_identity_for_slot(
            coordinator, action.slot
        ),
        "expired": True,
    }


async def apply_clear(
    self: Any,
    coordinator: Any,
    slot: int,
    *,
    preflight_read: bool = False,
    owner_identity_key: str | None = None,
    expired: bool = False,
):
    """Serialize intent, reset dispatch, and local-clear reconciliation."""
    async with async_slot_operation(coordinator, slot):
        if expired and verified_lifecycle_active(coordinator):
            return await _apply_expired_clear(
                self, coordinator, slot, owner_identity_key
            )
        return await _apply_clear_locked(
            self,
            coordinator,
            slot,
            preflight_read=preflight_read,
            owner_identity_key=owner_identity_key,
        )


async def _apply_clear_locked(
    self: Any,
    coordinator: Any,
    slot: int,
    *,
    preflight_read: bool = False,
    owner_identity_key: str | None = None,
):
    """Apply a CLEAR, RETRY_CLEAR, or RESET action for one slot."""
    operation_id = str(self._module.uuid.uuid4())
    expected_name = self.get_slot_name(slot) or None
    verified = verified_lifecycle_active(coordinator)
    if not verified and protected_registry_active(coordinator.hass):
        return self._operation_result_type(kind="clear", slot=slot, unconfirmed=True)
    guard = (
        capture_reservation_guard(
            self, coordinator, slot, owner_identity_key, include_code=False
        )
        if verified
        else None
    )
    intent = None
    if verified:
        intent = await _authorize_clear(self, coordinator, slot, owner_identity_key)
        if intent is None:
            return self._operation_result_type(
                kind="clear", slot=slot, unconfirmed=True
            )
    confirmation_intent = clear_confirmation_intent(intent, guard)
    if preflight_read:
        preflight_result = await _resolve_clear_preflight(
            self, coordinator, slot, expected_name, operation_id, confirmation_intent
        )
        if preflight_result is not None:
            if preflight_result.confirmed:
                report_set_refusal(self, coordinator, slot, None, "clear")
            return preflight_result
    await _set_pending_clear(self, slot, operation_id)
    result = await _dispatch_clear(
        self, coordinator, slot, expected_name, guarded_intent(intent, guard)
    )
    return await _apply_clear_result(
        self, slot, operation_id, confirmation_intent, result
    )


async def _apply_expired_clear(
    self: Any, coordinator: Any, slot: int, planned: str | None
) -> Any:
    """Reset an expired managed slot whatever its records still say.

    Only a slot outside the managed range, or one the operator excluded,
    is refused. The reset is always addressed through the verified
    lifecycle; when this entry's owner bound to the slot can be fenced,
    the fence records the clear for releasing the slot's owners.
    Unverified (legacy) lifecycles keep the plain clear path.
    """
    unconfirmed = self._operation_result_type(kind="clear", slot=slot, unconfirmed=True)
    if not in_managed_range(coordinator, slot):
        report_set_refusal(self, coordinator, slot, "target_unmanaged", "clear")
        return unconfirmed
    reset = expired_slot_reset(coordinator, slot)
    if reset is None:
        report_set_refusal(self, coordinator, slot, "capability_unavailable", "clear")
        return unconfirmed
    if reset.observed_empty():
        async with self._lock:
            # The slot may have been written while the lock was awaited.
            settled = reset.observed_empty() and in_managed_range(coordinator, slot)
            if settled:
                self.release_pending_clear_slot(slot, coordinator)
        if settled:
            report_set_refusal(self, coordinator, slot, None, "clear")
            return self._operation_result_type(kind="clear", slot=slot, confirmed=True)
    fenced = await _expired_clear_intent(coordinator, slot, planned)
    if not in_managed_range(coordinator, slot):
        report_set_refusal(self, coordinator, slot, "target_unmanaged", "clear")
        return unconfirmed
    report_set_refusal(self, coordinator, slot, None, "clear")
    self._logger.info(
        "Rental Control entry %s is clearing expired slot %d",
        rc_entry_id_of(coordinator),
        slot,
    )
    operation_id = str(self._module.uuid.uuid4())
    await _set_pending_clear(self, slot, operation_id)
    # The fence only records the clear for release bookkeeping; the reset
    # itself is sent through the lifecycle so no store check can refuse it.
    guarded = _in_range_only(coordinator, reset)
    result = await _dispatch_clear(self, coordinator, slot, None, guarded)
    return await _apply_clear_result(
        self, slot, operation_id, fenced, result, current=guarded
    )


def _in_range_only(coordinator: Any, intent: Any) -> Any:
    """Bind a managed-range recheck to every dispatch made through ``intent``."""
    slot = intent.slot
    prior = intent.dispatch_guard
    return replace(
        intent,
        dispatch_guard=lambda: (
            (prior is None or prior()) and in_managed_range(coordinator, slot)
        ),
    )


async def _expired_clear_intent(
    coordinator: Any, slot: int, planned: str | None
) -> Any:
    """Fence the expired clear under this entry's owner bound to the slot.

    The fence's confirmed tombstone proves the release of the slot's
    owners. None means no owner could carry it; the reset still happens.
    """
    from ..allocator.singleton import get_allocator
    from ..keymaster_operation_validation import _authorization_inputs

    rc_entry_id = rc_entry_id_of(coordinator)
    inputs = (
        _authorization_inputs(coordinator.hass, rc_entry_id) if rc_entry_id else None
    )
    allocator = get_allocator(coordinator.hass)
    if rc_entry_id is None or inputs is None or allocator is None:
        return None
    carrier = expired_clear_carrier(
        inputs.loaded.data,
        allocator._registry,
        rc_entry_id,
        inputs.keymaster_entry.entry_id,
        slot,
        planned,
    )
    if carrier is None:
        return None
    return await prepare_verified_intent(
        coordinator, slot, carrier, RESET_PROPERTIES, "pending_clear"
    )


async def _authorize_clear(
    self: Any,
    coordinator: Any,
    slot: int,
    owner_identity_key: str | None,
) -> Any:
    """Prepare the clear's verified intent and report any refusal once."""
    intent = None
    if owner_identity_key is not None:
        intent = await prepare_verified_intent(
            coordinator, slot, owner_identity_key, RESET_PROPERTIES, "pending_clear"
        )
    if intent is not None:
        report_set_refusal(self, coordinator, slot, None, "clear")
    elif owner_identity_key is None:
        report_set_refusal(self, coordinator, slot, "owner_missing", "clear")
    else:
        report_intent_refusal(self, coordinator, slot, owner_identity_key, "clear")
    return intent


async def _resolve_clear_preflight(
    self: Any,
    coordinator: Any,
    slot: int,
    expected_name: str | None,
    operation_id: str,
    intent: Any,
) -> Any:
    """Resolve an already-empty slot without repeating the reset command."""
    result = await self._preflight_clear_result(
        coordinator, slot, expected_name, intent=intent
    )
    if result is None or not result.confirmed or intent is None:
        return result
    if not _reservation_allows_clear(intent) or not (
        await async_resolve_verified_clear_fence(intent)
    ):
        await _set_pending_clear(self, slot, operation_id)
        return self._operation_result_type(kind="clear", slot=slot, unconfirmed=True)
    async with self._lock:
        if not _reservation_allows_clear(intent):
            self._pending_fences[slot] = operation_id
            self._pending_clear_slots[slot] = operation_id
            return self._operation_result_type(
                kind="clear", slot=slot, unconfirmed=True
            )
        self.release_pending_clear_slot(slot, coordinator)
    return result


def _reservation_allows_clear(intent: Any) -> bool:
    """Synchronously recheck the bound reservation guard, if any."""
    guard = getattr(intent, "dispatch_guard", None)
    return guard is None or bool(guard())


async def _set_pending_clear(self: Any, slot: int, operation_id: str) -> None:
    """Keep local slot state occupied while reset evidence is unresolved."""
    async with self._lock:
        self._pending_fences[slot] = operation_id
        self._pending_clear_slots[slot] = operation_id


async def _dispatch_clear(
    self: Any,
    coordinator: Any,
    slot: int,
    expected_name: str | None,
    intent: Any,
) -> Any:
    """Dispatch reset through the exact verified intent when it is active."""
    if intent is None:
        return await self._module.async_fire_clear_code(
            coordinator, slot, expected_name=expected_name
        )
    return await self._module.async_fire_clear_code(
        coordinator,
        slot,
        expected_name=expected_name,
        verified_intent=intent,
    )


async def _apply_clear_result(
    self: Any,
    slot: int,
    operation_id: str,
    intent: Any,
    result: Any,
    *,
    current: Any = None,
) -> Any:
    """Apply clear evidence while retaining the pending fence on uncertainty.

    ``current`` is a further dispatch target that must still stand, as
    the intent must, whenever the slot's local state is changed.
    """
    checks = [item for item in (intent, current) if item is not None]
    async with self._lock:
        for check in checks:
            if not await check.async_is_current(
                allow_native_empty_text=True
            ) or not _reservation_allows_clear(check):
                return self._operation_result_type(
                    kind="clear", slot=slot, unconfirmed=True
                )
        if self._pending_fences.get(slot) != operation_id:
            self._logger.warning(
                "Stale clear token for slot %d (expected %s, got %s)",
                slot,
                operation_id,
                self._pending_fences.get(slot),
            )
            return self._operation_result_type(
                kind="clear", slot=slot, unconfirmed=True
            )
        mutation = decide_clear_result_mutation(result)
        if mutation["clear_slot"] and not await _still_reset(current):
            return self._operation_result_type(
                kind="clear", slot=slot, unconfirmed=True
            )
        if mutation["record_error"]:
            _log_clear_not_confirmed(self, slot, result)
            self._record_slot_error(slot, mutation["record_error"])
        elif not mutation["clear_slot"]:
            self._logger.debug(
                "Clear unconfirmed for slot %d; slot remains pending-clear", slot
            )
    if not mutation["clear_slot"]:
        return result
    if intent is not None and not await async_resolve_verified_clear_fence(intent):
        return self._operation_result_type(kind="clear", slot=slot, unconfirmed=True)
    async with self._lock:
        # The carrier's fence is now tombstoned, so only ``current`` can
        # still be revalidated.
        if (
            self._pending_fences.get(slot) != operation_id
            or not all(map(_reservation_allows_clear, [intent, *checks]))
            or not await _still_reset(current)
        ):
            return self._operation_result_type(
                kind="clear", slot=slot, unconfirmed=True
            )
        self._logger.debug("Clear confirmed for slot %d; marking free", slot)
        self._pending_fences.pop(slot, None)
        self._pending_clear_slots.pop(slot, None)
        self._clear_assignment(slot)
        self._clear_slot_error(slot)
    return result


async def _still_reset(current: Any) -> bool:
    """Return whether ``current``'s slot is still observably empty, if any."""
    return current is None or (
        await current.async_is_current(allow_native_empty_text=True)
        and current.observed_empty()
    )


def _log_clear_not_confirmed(self: Any, slot: int, result: Any) -> None:
    """Log the original failed or lingering clear messages."""
    if result.failed:
        self._logger.warning(
            "Clear failed for slot %d; slot remains pending-clear",
            slot,
        )
        return
    self._logger.warning(
        "Clear not fully confirmed for slot %d; slot remains pending-clear",
        slot,
    )
