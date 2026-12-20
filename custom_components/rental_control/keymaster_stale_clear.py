# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear an expired managed slot unconditionally.

Rental Control owns every slot of its managed range; permanent manual
codes always live outside it. A slot the plan clears is planned for no
current or upcoming reservation of the entry, so it is expired: its code
is reset no matter which door code records, fences, holds or adoption
state still stand for it. The only boundary is the managed range itself,
minus slots the operator excluded.

When this entry's ledger has an owner bound to the slot, the reset is
carried by that owner's pending-clear fence, whose confirmed tombstone
lets the allocator release the slot's owners afterwards. Otherwise the
reset is addressed through the entry's verified Keymaster lifecycle
directly. Nothing here refuses because of what the slot's records say.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

from .allocator.association_references import ledger_allocation_references
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .coordinator_helpers import slot_exclusions
from .keymaster_lifecycle_registry import get_keymaster_lifecycle
from .keymaster_operation_models import _SERVICE_ALLOWLIST
from .keymaster_operation_models import VerifiedOperationRejected

RESET_PROPERTIES = (
    "button.code_slots:{slot}.reset",
    "text.code_slots:{slot}.name",
    "text.code_slots:{slot}.pin",
)


def rc_entry_id_of(coordinator: Any) -> str | None:
    """Return the coordinator's Rental Control entry ID."""
    config_entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(config_entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    return entry_id if isinstance(entry_id, str) and entry_id else None


def in_managed_range(coordinator: Any, slot: int) -> bool:
    """Return whether the slot is one the entry manages and may reset."""
    start = getattr(coordinator, "start_slot", None)
    count = getattr(coordinator, "max_events", None)
    rc_entry_id = rc_entry_id_of(coordinator)
    if not isinstance(start, int) or not isinstance(count, int) or not rc_entry_id:
        return False
    if not start <= slot < start + count:
        return False
    return slot not in slot_exclusions.load(coordinator.hass, rc_entry_id)


def expired_clear_carrier(
    data: dict[str, Any],
    registry: Any,
    rc_entry_id: str,
    keymaster_entry_id: str,
    slot: int,
    planned: str | None,
) -> str | None:
    """Return this entry's owner bound to the slot to carry the clear.

    An owner already carrying a pending clear of the slot is reused;
    otherwise the slot's persisted owner, then an ordinary owner, is
    preferred. None means no owner of this entry can carry it.
    """
    references: dict[str, str] = {}
    for record in registry.records.values():
        for owner in record.owners:
            if (
                owner.entry_id != rc_entry_id
                or owner.lockname != keymaster_entry_id
                or owner.slot != slot
            ):
                continue
            found = ledger_allocation_references(data, rc_entry_id, owner.identity_key)
            if found is not None and found[2] == slot:
                references[found[0]] = owner.identity_key
    for fence in data.get("pending_fences", []):
        if (
            validate_pending_fence(fence)
            and fence["fence_type"] == "pending_clear"
            and fence["rc_entry_id"] == rc_entry_id
            and fence["original_km_entry_id"] == keymaster_entry_id
            and fence["slot"] == slot
            and fence["owner_ref"] in references
        ):
            return references[fence["owner_ref"]]
    ranked = sorted(
        (
            identity != planned,
            is_observed_alias(identity) or is_forced_release_hold(identity),
            identity,
        )
        for identity in references.values()
    )
    return ranked[0][2] if ranked else None


@dataclass(frozen=True, slots=True)
class ExpiredSlotReset:
    """Address one managed slot's reset through the verified lifecycle.

    It quacks like a verified intent for the reset path, but carries no
    fence: it only stays current while the entry's Keymaster lifecycle
    generation that resolved its entities does.
    """

    hass: Any = field(repr=False, compare=False)
    rc_entry_id: str
    keymaster_entry_id: str
    generation: int
    slot: int
    entities: dict[str, str] = field(repr=False)
    dispatch_guard: Any = None

    def entity_id(self, property_key: str) -> str:
        """Return the resolved entity of one reset property."""
        entity_id = self.entities.get(property_key)
        if entity_id is None:
            raise VerifiedOperationRejected("capability_not_authorized")
        return entity_id

    def is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Return whether the resolving lifecycle generation still stands."""
        lifecycle = get_keymaster_lifecycle(self.hass, self.rc_entry_id)
        return (
            lifecycle is not None
            and lifecycle.keymaster_entry_id == self.keymaster_entry_id
            and lifecycle.generation == self.generation
        )

    async def async_is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Return whether the resolving lifecycle generation still stands."""
        return self.is_current()

    async def async_call(
        self,
        property_key: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        *,
        pre_dispatch_guard: Any = None,
    ) -> None:
        """Dispatch one reset-path call to the slot's resolved entity."""
        entity_id = self.entity_id(property_key)
        domain = property_key.split(".", maxsplit=1)[0]
        if service not in _SERVICE_ALLOWLIST.get(domain, frozenset()):
            raise VerifiedOperationRejected("service_not_authorized")
        if not self.is_current():
            raise VerifiedOperationRejected("operation_not_current")
        await self.hass.services.async_call(
            domain=domain,
            service=service,
            target={"entity_id": entity_id},
            service_data=service_data or {},
            blocking=True,
        )


def expired_slot_reset(coordinator: Any, slot: int) -> ExpiredSlotReset | None:
    """Resolve the slot's reset entities from the verified lifecycle."""
    rc_entry_id = rc_entry_id_of(coordinator)
    lifecycle = (
        get_keymaster_lifecycle(coordinator.hass, rc_entry_id) if rc_entry_id else None
    )
    if rc_entry_id is None or lifecycle is None:
        return None
    entities: dict[str, str] = {}
    for template in RESET_PROPERTIES:
        property_key = template.format(slot=slot)
        resolution = lifecycle.current.get(property_key)
        identity = getattr(resolution, "identity", None)
        if (
            resolution is None
            or resolution.entity_id is None
            or identity is None
            or identity.slot != slot
            or identity.keymaster_entry_id != lifecycle.keymaster_entry_id
            or identity.generation != lifecycle.generation
        ):
            return None
        entities[property_key] = resolution.entity_id
    return ExpiredSlotReset(
        hass=coordinator.hass,
        rc_entry_id=rc_entry_id,
        keymaster_entry_id=lifecycle.keymaster_entry_id,
        generation=lifecycle.generation,
        slot=slot,
        entities=entities,
    )
