# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verified and legacy clear application helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from homeassistant.util import dt as dt_util

from ..keymaster_operations import async_resolve_verified_clear_fence
from ..keymaster_operations import persisted_owner_identity_for_slot
from ..keymaster_operations import prepare_verified_intent
from ..keymaster_operations import protected_registry_active
from ..keymaster_operations import verified_lifecycle_active
from ..keymaster_slot_operations import async_slot_operation
from ..keymaster_stale_clear import CurrentStays
from ..keymaster_stale_clear import current_reservation_keys
from ..keymaster_stale_clear import current_reservation_slots
from ..keymaster_stale_clear import stale_clear_carrier
from ..reconciliation import ActionKind
from .apply_clear import decide_clear_result_mutation
from .apply_guard import capture_reservation_guard
from .apply_guard import clear_confirmation_intent
from .apply_guard import guarded_intent
from .set_refusals import report_intent_refusal
from .set_refusals import report_set_refusal

_SETTLED_KINDS = frozenset({ActionKind.NOOP, ActionKind.BLOCKED})


def clear_owner_arguments(
    coordinator: Any,
    action: Any,
    res_by_key: dict[str, Any],
    plan: Any = None,
) -> dict[str, Any]:
    """Name the clear's owner; a clear no reservation is planned for is stale.

    A stale clear may fall back to a carrier chosen from the slot's fresh
    lock evidence when the persisted mapping names no owner bound there.
    ``plan`` supplies the slot selected for each reservation.
    """
    desired = action.identity_key or action.desired_id
    if desired:
        return {"owner_identity_key": desired}
    now = dt_util.now()
    return {
        "owner_identity_key": persisted_owner_identity_for_slot(
            coordinator, action.slot
        ),
        "current_keys": current_reservation_keys(res_by_key.values(), now),
        "current_slots": current_reservation_slots(
            res_by_key.values(), now, _settled_selection(plan)
        ),
    }


def _settled_selection(plan: Any) -> dict[str, int]:
    """Return the plan's selected slots that this refresh leaves unwritten.

    A slot the same plan resets or rewrites may lose the PIN it shows now,
    so it cannot prove that a stay keeps its copy there.
    """
    selected = getattr(plan, "selected", None)
    if not isinstance(selected, Mapping):
        return {}
    written = {
        action.slot
        for action in getattr(plan, "actions", ())
        if action.kind not in _SETTLED_KINDS
    }
    return {
        key: slot
        for key, slot in selected.items()
        if isinstance(slot, int) and slot not in written
    }


async def apply_clear(
    self: Any,
    coordinator: Any,
    slot: int,
    *,
    preflight_read: bool = False,
    owner_identity_key: str | None = None,
    current_keys: frozenset[str] | None = None,
    current_slots: Mapping[str, int] | None = None,
):
    """Serialize intent, reset dispatch, and local-clear reconciliation."""
    async with async_slot_operation(coordinator, slot):
        return await _apply_clear_locked(
            self,
            coordinator,
            slot,
            preflight_read=preflight_read,
            owner_identity_key=owner_identity_key,
            current_keys=current_keys,
            current_slots=current_slots,
        )


async def _apply_clear_locked(
    self: Any,
    coordinator: Any,
    slot: int,
    *,
    preflight_read: bool = False,
    owner_identity_key: str | None = None,
    current_keys: frozenset[str] | None = None,
    current_slots: Mapping[str, int] | None = None,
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
        intent = await _authorize_clear(
            self, coordinator, slot, owner_identity_key, current_keys, current_slots
        )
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


async def _prepare_clear_intent(
    coordinator: Any,
    slot: int,
    owner_identity_key: str | None,
    verified: bool,
) -> Any:
    """Prepare a pending-clear fence only for an acknowledged owner."""
    if not verified or owner_identity_key is None:
        return None
    return await prepare_verified_intent(
        coordinator,
        slot,
        owner_identity_key,
        (
            f"button.code_slots:{slot}.reset",
            f"text.code_slots:{slot}.name",
            f"text.code_slots:{slot}.pin",
        ),
        "pending_clear",
    )


async def _authorize_clear(
    self: Any,
    coordinator: Any,
    slot: int,
    owner_identity_key: str | None,
    current_keys: frozenset[str] | None,
    current_slots: Mapping[str, int] | None = None,
) -> Any:
    """Prepare the clear's verified intent and report any refusal once.

    A clear no reservation is planned for (``current_keys`` given) is
    authorized by the slot's fresh evidence, under its persisted owner
    when that owner is bound there, else under a stale owner of the slot.
    """
    reason = None
    if current_keys is not None:
        intent, reason = await _prepare_stale_clear_intent(
            self,
            coordinator,
            slot,
            CurrentStays(current_keys, current_slots or {}),
            owner_identity_key,
        )
    else:
        intent = await _prepare_clear_intent(
            coordinator, slot, owner_identity_key, True
        )
    if reason is not None:
        report_set_refusal(self, coordinator, slot, reason, "clear")
    elif intent is not None:
        # A stale clear's dispatch guard reports once the reset is decided.
        if current_keys is None:
            report_set_refusal(self, coordinator, slot, None, "clear")
    elif owner_identity_key is None:
        report_set_refusal(self, coordinator, slot, "owner_missing", "clear")
    else:
        report_intent_refusal(self, coordinator, slot, owner_identity_key, "clear")
    return intent


async def _prepare_stale_clear_intent(
    self: Any,
    coordinator: Any,
    slot: int,
    current: CurrentStays,
    planned: str | None,
) -> tuple[Any, str | None]:
    """Fence the clear under the owner the slot's evidence names.

    ``(None, None)`` means the planned owner's own intent was refused.
    """
    from ..allocator.singleton import get_allocator
    from ..keymaster_operation_validation import _authorization_inputs

    config_entry = getattr(coordinator, "config_entry", None)
    rc_entry_id = getattr(config_entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    hass = coordinator.hass
    inputs = (
        _authorization_inputs(hass, rc_entry_id)
        if isinstance(rc_entry_id, str)
        else None
    )
    allocator = get_allocator(hass)
    if inputs is None or allocator is None or not isinstance(rc_entry_id, str):
        return None, "intent_unavailable"
    try:
        carrier, reason = stale_clear_carrier(
            coordinator, rc_entry_id, slot, current, inputs, allocator, planned
        )
    except Exception:
        self._logger.debug(
            "Stale clear evidence failed for slot %d", slot, exc_info=True
        )
        return None, "clear_evidence_failed"
    if carrier is None:
        return None, reason
    intent = await _prepare_clear_intent(coordinator, slot, carrier, True)

    def evidence_current() -> bool:
        """Recheck, right before each reset call, that the slot is stale.

        The outcome is reported here, where the clear is finally decided.
        """
        fresh = _authorization_inputs(hass, rc_entry_id)
        try:
            found = (
                stale_clear_carrier(
                    coordinator,
                    rc_entry_id,
                    slot,
                    current,
                    fresh,
                    allocator,
                    planned,
                )
                if fresh is not None
                else (None, "intent_unavailable")
            )
        except Exception:
            found = (None, "clear_evidence_failed")
        allowed = found == (carrier, None)
        refusal = None if allowed else found[1] or "clear_evidence_failed"
        report_set_refusal(self, coordinator, slot, refusal, "clear")
        return allowed

    if intent is not None:
        intent = replace(intent, dispatch_guard=evidence_current)
    if carrier == planned:
        return intent, None
    if intent is None:
        return None, "intent_unavailable"
    self._logger.info(
        "Rental Control entry %s is clearing slot %d: fresh lock reads show "
        "only door code records of ended or removed reservations stand for it",
        rc_entry_id,
        slot,
    )
    return intent, None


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
        self.release_pending_clear_slot(slot)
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
) -> Any:
    """Apply clear evidence while retaining the pending fence on uncertainty."""
    async with self._lock:
        if intent is not None and (
            not await intent.async_is_current(allow_native_empty_text=True)
            or not _reservation_allows_clear(intent)
        ):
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
        if self._pending_fences.get(slot) != operation_id or not (
            _reservation_allows_clear(intent)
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
