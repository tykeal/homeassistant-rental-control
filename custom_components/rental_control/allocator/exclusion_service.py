# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Home Assistant service for excluding one unreadable lock slot."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.core import ServiceCall
from homeassistant.core import SupportsResponse
from homeassistant.helpers import config_validation as cv
import probatio

from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..coordinator_helpers import exclusion_targets
from ..coordinator_helpers import slot_exclusions
from . import issuance
from .associations import AssociationMode
from .associations import AssociationTuple
from .exclusions import refusal_for_exclusion
from .models import ProtectionAuthorizationState

SERVICE_SET_SLOT_EXCLUSION = "set_slot_exclusion"
ATTR_LOCKNAME = "lockname"
ATTR_SLOT = "slot"
ATTR_EXCLUDED = "excluded"
ATTR_REASON = "reason"
ATTR_DRY_RUN = "dry_run"
# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ExclusionRequest:
    """Parsed operator request for one slot-exclusion invocation."""

    entity_id: str | None
    lockname: str | None
    slot: int
    excluded: bool = True
    reason: str | None = None
    dry_run: bool = False


def _positive_slot(value: Any) -> int:
    """Return a positive integer slot, rejecting bools and fractional values."""
    if isinstance(value, bool):
        raise probatio.Invalid("slot must be a positive integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise probatio.Invalid("slot must be a positive integer")
        return int(value)
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise probatio.Invalid("slot must be a positive integer")


SET_SLOT_EXCLUSION_SCHEMA = probatio.Schema(
    {
        probatio.Optional(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Optional(ATTR_LOCKNAME): cv.string,
        probatio.Required(ATTR_SLOT): probatio.All(
            _positive_slot, probatio.Range(min=1)
        ),
        probatio.Optional(ATTR_EXCLUDED, default=True): cv.boolean,
        probatio.Optional(ATTR_REASON): cv.string,
        probatio.Optional(ATTR_DRY_RUN, default=False): cv.boolean,
    }
)


def register_set_slot_exclusion_service(hass: HomeAssistant) -> None:
    """Register the slot-exclusion service once for the domain."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_SLOT_EXCLUSION):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SLOT_EXCLUSION,
        _handle_set_slot_exclusion(hass),
        schema=SET_SLOT_EXCLUSION_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _handle_set_slot_exclusion(hass: HomeAssistant) -> Any:
    """Return the bound slot-exclusion service handler."""

    async def handler(call: ServiceCall) -> dict[str, Any]:
        """Handle one slot-exclusion service call."""
        return await _handle_set_slot_exclusion_call(hass, call)

    return handler


async def _handle_set_slot_exclusion_call(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Handle one parsed slot-exclusion service call."""
    request = ExclusionRequest(
        entity_id=call.data.get(ATTR_ENTITY_ID),
        lockname=call.data.get(ATTR_LOCKNAME),
        slot=int(call.data[ATTR_SLOT]),
        excluded=bool(call.data[ATTR_EXCLUDED]),
        reason=call.data.get(ATTR_REASON),
        dry_run=bool(call.data[ATTR_DRY_RUN]),
    )
    target, refusal = exclusion_targets.resolve_exclusion_target(
        hass,
        entity_id=request.entity_id,
        lockname=request.lockname,
        slot=request.slot,
        excluded=request.excluded,
    )
    if refusal or target is None:
        return _response(request, refusal or "missing_target", None, [])
    stored = slot_exclusions.load(hass, target.entry_id)
    if request.excluded:
        association_refusal = _verified_association_refusal(hass, target)
        if association_refusal is not None:
            return _response(request, association_refusal, target, sorted(stored))
        guard = await _guard_refusal(hass, target, request.slot)
        if guard is not None:
            return _response(request, guard, target, sorted(stored))
        resulting = {**stored, request.slot: request.reason}
    else:
        resulting = {
            slot: reason for slot, reason in stored.items() if slot != request.slot
        }
    changed = resulting != stored
    if request.dry_run:
        return _response(request, None, target, sorted(resulting), changed=changed)

    if changed:
        slot_exclusions.persist_excluded_slots(hass, target.entry_id, resulting)
        _LOGGER.info(
            "Rental Control entry %s %s slot %s on lock %s (reason: %s)",
            target.entry_id,
            "excluded" if request.excluded else "restored",
            request.slot,
            _display_name(target) or "unknown lock",
            request.reason or "none given",
        )
    return _response(request, None, target, sorted(resulting), changed=changed)


def _verified_association_refusal(
    hass: HomeAssistant, target: exclusion_targets.ExclusionTarget
) -> str | None:
    """Require the active protected backend's exact association for creation.

    The historical allocator remains untouched while protected storage is
    absent. Once the protected backend is present, a missing, stale, or
    unresolved tuple cannot authorize a new exclusion.
    """
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return "association_unavailable"
    store = domain_data.get(PROTECTED_REGISTRY_STORE)
    if store is None:
        return None
    if (
        getattr(store, "authorization_state", None)
        is not ProtectionAuthorizationState.READY
    ):
        return "association_unavailable"
    entry = hass.config_entries.async_get_entry(target.entry_id)
    if entry is None:
        return "association_unverified"
    configured = AssociationTuple.from_config(entry.data)
    try:
        acknowledged = store.association_for_entry(target.entry_id)
    except Exception:
        return "association_unavailable"
    if (
        configured is None
        or configured != acknowledged
        or configured.mode is not AssociationMode.VERIFIED
        or configured.verified_keymaster_entry_id is None
    ):
        return "association_unverified"
    from ..keymaster_lifecycle import get_keymaster_lifecycle

    lifecycle = get_keymaster_lifecycle(hass, target.entry_id)
    if (
        lifecycle is None
        or lifecycle.keymaster_entry_id != configured.verified_keymaster_entry_id
        or not lifecycle.current
    ):
        return "association_unavailable"
    return None


async def _guard_refusal(
    hass: HomeAssistant, target: exclusion_targets.ExclusionTarget, slot: int
) -> str | None:
    """Return why this slot may not be excluded, or None when it may."""
    from ..coordinator_helpers.cycle_requests import build_cycle_observation
    from ..coordinator_helpers.cycle_requests import verified_observation_identity
    from .reissue_preview import observe_managed_slots_without_mutation
    from .singleton import async_get_or_create_allocator

    coordinator = target.coordinator
    identity = verified_observation_identity(hass, target.entry_id)
    managed_slots = (
        observe_managed_slots_without_mutation(coordinator)
        if target.lockname is not None
        else []
    )
    observation = (
        build_cycle_observation(target.entry_id, target.lockname, managed_slots)
        if identity is None
        else build_cycle_observation(
            target.entry_id,
            target.lockname,
            managed_slots,
            keymaster_entry_id=identity[0],
            keymaster_generation=identity[1],
        )
    )
    allocator = await async_get_or_create_allocator(hass)
    claimed = (
        issuance.claimed_slots(allocator, target.entry_id, target.lockname)
        if target.lockname is not None
        else frozenset()
    )
    return refusal_for_exclusion(
        slot,
        start_slot=getattr(coordinator, "start_slot", 0),
        max_events=getattr(coordinator, "max_events", 0),
        unreadable_slots=observation.unreadable_slots,
        managed_slots=observation.managed_slots,
        claimed_slots=claimed,
    )


def _response(
    request: ExclusionRequest,
    refusal: str | None,
    target: exclusion_targets.ExclusionTarget | None,
    excluded_slots: list[int],
    *,
    changed: bool = False,
) -> dict[str, Any]:
    """Build the service response for one exclusion call."""
    response: dict[str, Any] = {
        "status": "refused" if refusal else "ok",
        "entry_id": target.entry_id if target else None,
        "lockname": _display_name(target) if target else request.lockname,
        "slot": request.slot,
        "excluded": request.excluded,
        "changed": False if refusal else changed,
        "excluded_slots": excluded_slots,
        "dry_run": request.dry_run,
    }
    if refusal:
        response["reason"] = refusal
    return response


def _display_name(target: exclusion_targets.ExclusionTarget) -> str | None:
    """Return the lock name shown to callers instead of the lock key."""
    return target.display_name if target.display_name is not None else target.lockname


__all__ = [
    "SERVICE_SET_SLOT_EXCLUSION",
    "SET_SLOT_EXCLUSION_SCHEMA",
    "ExclusionRequest",
    "register_set_slot_exclusion_service",
]
