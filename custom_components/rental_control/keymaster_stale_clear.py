# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Clear an expired managed slot unconditionally.

Rental Control owns every slot of its managed range; permanent manual
codes always live outside it. A slot the plan clears is planned for no
current or upcoming reservation of the entry, so it is expired: its code
is reset no matter which door code records, fences, holds or adoption
state still stand for it. The only boundary is the managed range itself,
minus slots the operator excluded.

The reset is addressed through the entry's verified Keymaster lifecycle.
When this entry's ledger has an owner bound to the slot, that owner's
pending-clear fence records the clear too, and its confirmed tombstone
lets the allocator release the slot's owners afterwards. Nothing here
refuses because of what the slot's records say.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

from .allocator.association_references import ledger_allocation_references
from .allocator.associations import AssociationMode
from .allocator.associations import AssociationTuple
from .allocator.registry import is_observed_alias
from .allocator.registry_safety_models import validate_pending_fence
from .allocator.reissue_holds import is_forced_release_hold
from .const import CONF_MAX_EVENTS
from .const import CONF_START_SLOT
from .coordinator_helpers import slot_exclusions
from .helpers import is_cleared_keymaster_text_state
from .keymaster_identity import CapabilityIdentity
from .keymaster_identity import CapabilityStatus
from .keymaster_identity import resolve_capability_identity
from .keymaster_identity import slot_value_observable
from .keymaster_lifecycle_registry import get_keymaster_lifecycle
from .keymaster_operation_models import _SERVICE_ALLOWLIST
from .keymaster_operation_models import VerifiedOperationRejected

RESET_PROPERTIES = (
    "button.code_slots:{slot}.reset",
    "text.code_slots:{slot}.name",
    "text.code_slots:{slot}.pin",
)
# Statuses meaning the resolved entity is no longer this slot's own.
_MISADDRESSED = frozenset(
    (
        CapabilityStatus.INVALID_IDENTITY,
        CapabilityStatus.KEYMASTER_NOT_FOUND,
        CapabilityStatus.KEYMASTER_NOT_LOADED,
        CapabilityStatus.MISSING,
        CapabilityStatus.AMBIGUOUS,
        CapabilityStatus.WRONG_DOMAIN,
        CapabilityStatus.WRONG_PLATFORM,
        CapabilityStatus.WRONG_CONFIG_ENTRY,
        CapabilityStatus.DISABLED,
    )
)


def rc_entry_id_of(coordinator: Any) -> str | None:
    """Return the coordinator's Rental Control entry ID."""
    config_entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(config_entry, "entry_id", None) or getattr(
        coordinator, "_entry_id", None
    )
    return entry_id if isinstance(entry_id, str) and entry_id else None


def _within(start: Any, count: Any, slot: int) -> bool:
    """Return whether ``slot`` lies in the range ``start`` spans ``count``."""
    try:
        first, size = int(str(start)), int(str(count))
    except ValueError:
        return False
    return first <= slot < first + size


def in_managed_range(coordinator: Any, slot: int) -> bool:
    """Return whether the slot is one the entry manages and may reset.

    The slot must lie in both the coordinator's range and the one the
    live config entry holds, which an options change publishes first.
    """
    rc_entry_id = rc_entry_id_of(coordinator)
    config_entry = getattr(coordinator, "config_entry", None)
    data = getattr(config_entry, "data", None) or {}
    if not rc_entry_id or not (
        _within(coordinator.start_slot, coordinator.max_events, slot)
        and _within(data.get(CONF_START_SLOT), data.get(CONF_MAX_EVENTS), slot)
    ):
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
    generation that resolved its entities does and each entity still
    resolves, in the live registry, to this slot's own property.
    """

    hass: Any = field(repr=False, compare=False)
    rc_entry_id: str
    keymaster_entry_id: str
    generation: int
    slot: int
    entities: dict[str, str] = field(repr=False)
    identities: dict[str, CapabilityIdentity] = field(repr=False)
    dispatch_guard: Any = None

    def entity_id(self, property_key: str) -> str:
        """Return the resolved entity of one reset property."""
        entity_id = self.entities.get(property_key)
        if entity_id is None:
            raise VerifiedOperationRejected("capability_not_authorized")
        return entity_id

    def _resolve(self, property_key: str) -> Any:
        """Resolve one property's entity in the live registry."""
        return resolve_capability_identity(self.hass, self.identities[property_key])

    def _lock_still_selected(self) -> bool:
        """Return whether the entry still selects the resolving lock."""
        config_entry = self.hass.config_entries.async_get_entry(self.rc_entry_id)
        data = getattr(config_entry, "data", None)
        association = AssociationTuple.from_config(data) if data is not None else None
        return (
            association is not None
            and association.mode is AssociationMode.VERIFIED
            and association.verified_keymaster_entry_id == self.keymaster_entry_id
        )

    def is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Return whether the lifecycle and every entity address still stand."""
        lifecycle = get_keymaster_lifecycle(self.hass, self.rc_entry_id)
        if (
            lifecycle is None
            or lifecycle.keymaster_entry_id != self.keymaster_entry_id
            or lifecycle.generation != self.generation
            or not self._lock_still_selected()
        ):
            return False
        for property_key, entity_id in self.entities.items():
            resolution = self._resolve(property_key)
            if resolution.status in _MISADDRESSED or resolution.entity_id != entity_id:
                return False
        return True

    def _observed_values(self) -> list[str] | None:
        """Return the slot's name and PIN states when freshly observable.

        Masked, restored or otherwise unobservable values give None.
        """
        values: list[str] = []
        for property_key, entity_id in self.entities.items():
            if property_key.startswith("button."):
                continue
            resolution = self._resolve(property_key)
            state = self.hass.states.get(entity_id)
            if (
                resolution.entity_id != entity_id
                or not slot_value_observable(resolution)
                or state is None
            ):
                return None
            values.append(state.state)
        return values if self.is_current() else None

    def observed_empty(self) -> bool:
        """Return whether the slot's name and PIN are freshly read as empty."""
        values = self._observed_values()
        return values is not None and all(map(is_cleared_keymaster_text_state, values))

    async def async_is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Return whether the reset still addresses this slot.

        Reads taken to confirm the reset must also be observable.
        """
        if allow_native_empty_text:
            return self._observed_values() is not None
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
        for guard in (self.dispatch_guard, pre_dispatch_guard):
            if guard is not None and not guard():
                raise VerifiedOperationRejected("operation_not_current")
        await self.hass.services.async_call(
            domain=domain,
            service=service,
            target={"entity_id": entity_id},
            service_data=service_data or {},
            blocking=True,
        )
        if not await self.async_is_current(allow_native_empty_text=True):
            # The reset may have happened; report it unconfirmed for retry.
            raise VerifiedOperationRejected("operation_invalidated_after_dispatch")


def expired_slot_reset(coordinator: Any, slot: int) -> ExpiredSlotReset | None:
    """Resolve the slot's reset entities from the verified lifecycle."""
    rc_entry_id = rc_entry_id_of(coordinator)
    lifecycle = (
        get_keymaster_lifecycle(coordinator.hass, rc_entry_id) if rc_entry_id else None
    )
    if rc_entry_id is None or lifecycle is None:
        return None
    entities: dict[str, str] = {}
    identities: dict[str, CapabilityIdentity] = {}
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
        identities[property_key] = identity
    reset = ExpiredSlotReset(
        hass=coordinator.hass,
        rc_entry_id=rc_entry_id,
        keymaster_entry_id=lifecycle.keymaster_entry_id,
        generation=lifecycle.generation,
        slot=slot,
        entities=entities,
        identities=identities,
    )
    return reset if reset.is_current() else None
