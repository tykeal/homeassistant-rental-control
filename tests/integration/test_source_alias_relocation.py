# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Move a reservation off a slot whose operator code an alias protects."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from custom_components.rental_control.allocator.reissue_holds import (
    forced_release_hold_key,
)
from custom_components.rental_control.keymaster_owner_fallback import (
    async_bind_owner_for_planned_set,
)

from tests.integration.test_owner_slot_relocation import _fences
from tests.integration.test_owner_slot_relocation import _location
from tests.integration.test_owner_slot_relocation import _set_properties
from tests.integration.test_owner_slot_relocation import _setup
from tests.integration.test_unfenced_owner_relocation import _owner
from tests.integration.test_unfenced_owner_relocation import _prepare
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID

# Slots 16 and 18 stand for the field's slots 26 and 28.
_BOOKING_CODE = "6396"
_MANUAL_CODE = "8642"
_ALIAS = f"previous:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:16"


def _physical_owners(alias_code: str, *, hold: bool) -> list[tuple[str, Any]]:
    """Return booking C at slot 16 and a physical owner of slot 16."""
    key = (
        forced_release_hold_key("previous", _RC_ENTRY_ID, _KM_ENTRY_ID, 16)
        if hold
        else _ALIAS
    )
    return [
        (_BOOKING_CODE, _owner("c", 16)),
        (alias_code, _owner(key, 16, observed=not hold)),
    ]


async def _bind(coordinator: Any, slot: int = 18) -> str | None:
    """Run the SET path's owner binding of booking C for ``slot``."""
    return await async_bind_owner_for_planned_set(
        coordinator, slot, "c", _set_properties(slot)
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("fenced", [False, True])
async def test_manual_code_alias_does_not_strand_booking(
    hass, tmp_path: Path, hold: bool, fenced: bool
) -> None:
    """The field case: an operator code at C's old slot, C planned for 18.

    The alias (or hold) reserves the operator's code, not C's, so C moves
    to the free planned slot while slot 16 and its reservation stay.
    """
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, _physical_owners(_MANUAL_CODE, hold=hold)
    )
    if fenced:
        assert await _prepare(hass, "c", 16) is not None
    lock.pins[16] = _MANUAL_CODE
    physical = deepcopy(allocator._registry.records[_MANUAL_CODE])

    assert await _bind(coordinator) is None

    assert _location(allocator, "c") == (_KM_ENTRY_ID, 18)
    assert allocator._registry.records[_MANUAL_CODE] == physical
    assert [fence["slot"] for fence in _fences(store)] == [18]
    assert await _prepare(hass, "c", 18) is not None
    assert lock.pins == {16: _MANUAL_CODE}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_alias_of_moving_code_still_refuses(hass, tmp_path: Path) -> None:
    """An alias reserving C's own code at its old slot keeps C in place."""
    coordinator, store, allocator, lock = await _setup(
        hass, tmp_path, _physical_owners(_BOOKING_CODE, hold=False)
    )
    ledger, fences = deepcopy(allocator._registry), _fences(store)

    assert await _bind(coordinator) == "owner_shared"

    assert allocator._registry == ledger
    assert _fences(store) == fences
    assert await _prepare(hass, "c", 18) is None
    assert lock.pins == {}
