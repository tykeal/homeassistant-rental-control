# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Route reconciliation tests through the verified writers with a fake intent.

Production resolves every Keymaster address from the entity registry through
a :class:`VerifiedOperationIntent`. Scenario tests that do not stand up a
Keymaster config entry use :func:`fake_verified_route` instead: it grants a
fake intent whose addresses are fixed test entity IDs, so the real verified
set, clear, and date writers run against mocked Home Assistant state.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from contextlib import ExitStack
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

_FIELDS = {
    "accesslimit_date_range_enabled": "use_date_range_limits",
    "accesslimit_date_range_start": "date_range_start",
    "accesslimit_date_range_end": "date_range_end",
}

_APPLY = "custom_components.rental_control.event_overrides_helpers.shell_apply"
_CLEAR = "custom_components.rental_control.event_overrides_helpers.shell_apply_clear"


def fake_entity_id(prefix: str, property_key: str) -> str:
    """Return the fixed test entity ID for one logical Keymaster property."""
    domain, logical = property_key.split(".", maxsplit=1)
    slot, name = logical.removeprefix("code_slots:").split(".", maxsplit=1)
    return f"{domain}.{prefix}_code_slot_{slot}_{_FIELDS.get(name, name)}"


@dataclass(frozen=True)
class FakeVerifiedIntent:
    """Stand in for a verified intent that is always current."""

    hass: Any
    slot: int
    prefix: str
    dispatch_guard: Callable[[], bool] | None = field(default=None, compare=False)

    def entity_id(self, property_key: str) -> str:
        """Return the fixed test address of ``property_key``."""
        return fake_entity_id(self.prefix, property_key)

    async def async_call(
        self,
        property_key: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        *,
        pre_dispatch_guard: Callable[[], bool] | None = None,
    ) -> None:
        """Dispatch like the verified intent, minus registry revalidation."""
        from custom_components.rental_control.keymaster_operation_models import (
            VerifiedOperationRejected,
        )

        if self.dispatch_guard is not None and not self.dispatch_guard():
            raise VerifiedOperationRejected("operation_not_current")
        if pre_dispatch_guard is not None and not pre_dispatch_guard():
            raise VerifiedOperationRejected("operation_not_current")
        await self.hass.services.async_call(
            domain=property_key.split(".", maxsplit=1)[0],
            service=service,
            target={"entity_id": self.entity_id(property_key)},
            service_data=service_data or {},
            blocking=True,
        )

    async def async_is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Report the fake authorization as current."""
        return True

    def is_current(self, *, allow_native_empty_text: bool = False) -> bool:
        """Report the fake authorization as current."""
        return True

    def invalidation_reason(self) -> str | None:
        """Report no invalidation."""
        return None


def fake_intent(coordinator: Any, slot: int) -> Any:
    """Return a fake intent addressed under the coordinator's lock prefix."""
    return FakeVerifiedIntent(coordinator.hass, slot, coordinator.lockname)


@contextmanager
def fake_verified_route(prefix: str | None = None) -> Iterator[None]:
    """Let reconciliation dispatch through the verified writers in tests.

    Addresses use ``prefix`` when given, else the coordinator's lock name.
    """

    def _intent(coordinator: Any, slot: int, *_args: Any, **_kwargs: Any) -> Any:
        """Grant a fake intent for the requested slot."""
        return FakeVerifiedIntent(
            coordinator.hass, slot, prefix or coordinator.lockname
        )

    async def _async_intent(*args: Any, **kwargs: Any) -> Any:
        """Grant a fake intent for the requested slot."""
        return _intent(*args, **kwargs)

    async def _prepare_set(_self: Any, coordinator: Any, slot: int, _key: str) -> Any:
        """Grant a fake set intent without binding an allocator owner."""
        return _intent(coordinator, slot)

    async def _authorize(_self: Any, coordinator: Any, slot: int, _key: Any) -> Any:
        """Grant a fake clear intent whatever owner the clear names."""
        return _intent(coordinator, slot)

    async def _apply_clear(
        self: Any,
        coordinator: Any,
        slot: int,
        *,
        preflight_read: bool = False,
        owner_identity_key: str | None = None,
        expired: bool = False,
    ) -> Any:
        """Clear expired slots through the ordinary verified clear path."""
        from custom_components.rental_control.event_overrides_helpers import (
            shell_apply_clear,
        )
        from custom_components.rental_control.keymaster_slot_operations import (
            async_slot_operation,
        )

        async with async_slot_operation(coordinator, slot):
            return await shell_apply_clear._apply_clear_locked(
                self,
                coordinator,
                slot,
                preflight_read=preflight_read,
                owner_identity_key=owner_identity_key,
            )

    with ExitStack() as stack:
        for target in (_APPLY, _CLEAR):
            stack.enter_context(
                patch(f"{target}.verified_lifecycle_active", return_value=True)
            )
            stack.enter_context(
                patch(f"{target}.capture_reservation_guard", return_value=None)
            )
            stack.enter_context(
                patch(f"{target}.prepare_verified_intent", side_effect=_async_intent)
            )
        stack.enter_context(patch(f"{_APPLY}._prepare_set_intent", _prepare_set))
        stack.enter_context(patch(f"{_CLEAR}._authorize_clear", _authorize))
        stack.enter_context(
            patch(
                f"{_CLEAR}.async_resolve_verified_clear_fence",
                AsyncMock(return_value=True),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.rental_control.event_overrides."
                "EventOverrides._apply_clear",
                _apply_clear,
            )
        )
        yield


@contextmanager
def fake_verified_reads() -> Iterator[None]:
    """Let coordinator slot reads observe the fixed test entity IDs.

    Stands in for a verified Keymaster lifecycle so store adoption and
    physical reconciliation see mocked slot state under the coordinator's
    lock prefix.
    """
    from custom_components.rental_control.coordinator_helpers.models import (
        KeymasterSlotSnapshot,
    )
    from custom_components.rental_control.keymaster_runtime import (
        coordinator_code_publication_allowed,
    )
    from custom_components.rental_control.keymaster_runtime import (
        coordinator_keymaster_runtime_enabled,
    )
    from custom_components.rental_control.keymaster_runtime import (
        protected_legacy_unresolved,
    )

    def _state(coordinator: Any, slot: int, name: str) -> str | None:
        """Return the mocked state of one slot field."""
        domain = name.split(".", maxsplit=1)[0]
        key = f"{domain}.code_slots:{slot}.{name.split('.', maxsplit=1)[1]}"
        state = coordinator.hass.states.get(fake_entity_id(coordinator.lockname, key))
        return state.state if state is not None else None

    def _snapshot(self: Any, slot: int) -> Any:
        """Read a slot snapshot from the fixed test entity IDs."""
        if not coordinator_keymaster_runtime_enabled(
            self
        ) or not coordinator_code_publication_allowed(self):
            return KeymasterSlotSnapshot(slot=slot)
        return KeymasterSlotSnapshot(
            slot=slot,
            name_state=_state(self, slot, "text.name"),
            pin_state=_state(self, slot, "text.pin"),
            use_date_range_state=_state(
                self, slot, "switch.accesslimit_date_range_enabled"
            ),
            enabled_state=_state(self, slot, "switch.enabled"),
            start_state=_state(self, slot, "datetime.accesslimit_date_range_start"),
            end_state=_state(self, slot, "datetime.accesslimit_date_range_end"),
        )

    def _observed_pin(self: Any, slot: int) -> str | None:
        """Read the slot PIN from the fixed test entity ID."""
        if not coordinator_keymaster_runtime_enabled(
            self
        ) or protected_legacy_unresolved(self):
            return None
        return _state(self, slot, "text.pin")

    shell = "custom_components.rental_control.coordinator_helpers"
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                f"{shell}.coordinator_setup_shell.CoordinatorSetupMixin."
                "_read_slot_snapshot",
                _snapshot,
            )
        )
        stack.enter_context(
            patch(
                f"{shell}.coordinator_store_shell.CoordinatorStoreMixin._observed_pin",
                _observed_pin,
            )
        )
        yield
