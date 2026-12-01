# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify lock records follow the Keymaster entry ID and heal when misplaced."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import LOCK_MANAGER
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers.lock_link import (
    async_reconcile_lock_link,
)
from custom_components.rental_control.keymaster_runtime import derived_lock_name
from custom_components.rental_control.keymaster_runtime import lock_tracking_key

from tests.integration.test_lock_link_transition import _LEGACY_FRONT
from tests.integration.test_lock_link_transition import OTHER
from tests.integration.test_lock_link_transition import E
from tests.integration.test_lock_link_transition import _durable
from tests.integration.test_lock_link_transition import _identities
from tests.integration.test_lock_link_transition import _lockless
from tests.integration.test_lock_link_transition import _owner
from tests.integration.test_lock_link_transition import _seed
from tests.integration.test_lock_link_transition import _verified

_KM = "km-k"


def _keymaster(hass: Any, name: str = "Front Door") -> MockConfigEntry:
    """Add the loaded Keymaster entry the verified entry is linked to."""
    entry = MockConfigEntry(
        domain=LOCK_MANAGER,
        title=name,
        entry_id=_KM,
        data={"lockname": name, "lock_entity_id": "lock.front_door"},
    )
    entry.add_to_hass(hass)
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    return entry


def _entry(hass: Any) -> Any:
    """Return the seeded Rental Control entry."""
    entry = hass.config_entries.async_get_entry(E)
    assert entry is not None
    return entry


async def _seed_verified(hass: Any, tmp_path: Path, owners: list, **kwargs: Any):
    """Seed a linked entry with the given records and expose the allocator."""
    allocator, store = await _seed(
        hass, tmp_path, {E: _verified(_KM)}, owners, **kwargs
    )
    hass.data[DOMAIN][ALLOCATOR] = allocator
    _keymaster(hass)
    return allocator, store


async def test_development_build_records_heal_once_without_contacting_the_lock(
    hass, tmp_path: Path
) -> None:
    """Name-keyed records of a linked entry are released in one commit."""
    allocator, store = await _seed_verified(
        hass,
        tmp_path,
        [
            ("1111", _owner(E, "booking", "front_door", 3)),
            ("2222", _owner(E, "seen:observed:rc-e:front_door:4", "front_door", 4)),
            ("3333", _owner(E, "calendar", None, None)),
        ],
        fenced={"booking": _KM},
    )
    before = _verified(_KM)
    with patch("homeassistant.core.ServiceRegistry.async_call") as service_call:
        result = await async_reconcile_lock_link(hass, _entry(hass))

    assert result.committed and not result.heal_pending
    service_call.assert_not_called()
    assert _identities(allocator) == {"calendar": None}
    data = _durable(store)
    assert data["pending_fences"] == []
    assert data["tombstones"][-1]["resolution_kind"] == "association_released"
    healed = AssociationTuple.from_config(_entry(hass).data)
    assert healed is not None
    assert healed.mode is AssociationMode.VERIFIED
    assert healed.verified_keymaster_entry_id == _KM
    assert healed.association_generation == before.association_generation + 1
    assert not hass.states.async_all("persistent_notification")

    transaction_id = data["transaction_id"]
    again = await async_reconcile_lock_link(hass, _entry(hass))
    assert not again.committed and not again.heal_pending
    assert _durable(store)["transaction_id"] == transaction_id


async def test_records_keyed_by_the_keymaster_id_need_no_heal(
    hass, tmp_path: Path
) -> None:
    """A correctly keyed entry reconciles with no commit and no store save."""
    _allocator, store = await _seed_verified(
        hass, tmp_path, [("1111", _owner(E, "booking", _KM, 3))]
    )

    with patch.object(store, "async_commit") as commit:
        result = await async_reconcile_lock_link(hass, _entry(hass))

    assert not result.committed and not result.heal_pending
    commit.assert_not_called()


async def test_keymaster_rename_keeps_every_record_and_reference(
    hass, tmp_path: Path
) -> None:
    """Renaming the Keymaster lock changes the shown name, never the key."""
    allocator, store = await _seed_verified(
        hass,
        tmp_path,
        [("1111", _owner(E, "booking", _KM, 3))],
        fenced={"booking": _KM},
    )
    before = _durable(store)
    data = _entry(hass).data
    assert derived_lock_name(hass, data) == "Front Door"
    keymaster = hass.config_entries.async_get_entry(_KM)
    hass.config_entries.async_update_entry(
        keymaster, data={**keymaster.data, "lockname": "Garden Gate"}
    )

    result = await async_reconcile_lock_link(hass, _entry(hass))

    assert derived_lock_name(hass, data) == "Garden Gate"
    assert lock_tracking_key(data) == _KM
    assert not result.committed
    assert _durable(store) == before
    assert _identities(allocator) == {"booking": _KM}


async def test_heal_waits_for_the_store_and_retries_on_refresh(
    hass, tmp_path: Path
) -> None:
    """Codes stay withheld while the store is unavailable, then heal commits."""
    allocator, store = await _seed_verified(
        hass, tmp_path, [("1111", _owner(E, "booking", "front_door", 3))]
    )
    hass.data[DOMAIN].pop(PROTECTED_REGISTRY_STORE)
    allocator._protection_required = True

    setup = await async_reconcile_lock_link(hass, _entry(hass))
    assert setup.heal_pending and not setup.committed

    coordinator = SimpleNamespace(
        config_entry=_entry(hass),
        lock_link_heal_pending=True,
        lock_link_reload_pending=False,
    )
    still = await async_reconcile_lock_link(hass, _entry(hass), coordinator)
    assert still.heal_pending and coordinator.lock_link_heal_pending

    hass.data[DOMAIN][PROTECTED_REGISTRY_STORE] = store
    healed = await async_reconcile_lock_link(hass, _entry(hass), coordinator)

    assert healed.committed
    assert coordinator.lock_link_heal_pending is False
    assert coordinator.lock_link_reload_pending is True
    assert _identities(allocator) == {}


async def test_unprotected_install_never_withholds_for_a_heal(hass) -> None:
    """Without a protected registry there is nothing to heal or wait for."""
    MockConfigEntry(
        domain=DOMAIN, entry_id=E, data=_verified(_KM).merge_into_config({})
    ).add_to_hass(hass)

    result = await async_reconcile_lock_link(hass, _entry(hass))

    assert not result.committed and not result.heal_pending


async def test_lockless_and_unlinked_entries_are_never_healed(
    hass, tmp_path: Path
) -> None:
    """Only linked entries heal; parked and lockless records stay put."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _LEGACY_FRONT, OTHER: _lockless()},
        [
            ("1111", _owner(E, "parked", "front_door", 3)),
            ("2222", _owner(OTHER, "calendar", None, None)),
        ],
    )
    hass.data[DOMAIN][ALLOCATOR] = allocator
    before = _durable(store)

    for entry_id in (E, OTHER):
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        result = await async_reconcile_lock_link(hass, entry)
        assert not result.committed and not result.heal_pending

    assert _durable(store) == before
    assert _identities(allocator) == {"parked": "front_door", "calendar": None}


async def test_parked_records_keep_their_codes_reserved(hass, tmp_path: Path) -> None:
    """An unlinked entry's parked code is never handed to another entry."""
    allocator, _store = await _seed(
        hass,
        tmp_path,
        {E: _LEGACY_FRONT},
        [("1111", _owner(E, "parked", "front_door", 3))],
    )
    assert not allocator._registry.is_available("1111", 4, "guest")
    assert allocator._registry.code_for_identity("parked") == "1111"


async def test_failed_heal_stays_pending_and_keeps_the_records(
    hass, tmp_path: Path
) -> None:
    """A heal the store refuses keeps codes withheld until a retry succeeds."""
    allocator, _store = await _seed_verified(
        hass, tmp_path, [("1111", _owner(E, "booking", "front_door", 3))]
    )
    refused = SimpleNamespace(committed=False, transaction=None)

    with patch(
        "custom_components.rental_control.coordinator_helpers.lock_link."
        "async_commit_lock_link_transition",
        return_value=refused,
    ):
        result = await async_reconcile_lock_link(hass, _entry(hass))

    assert not result.committed and result.heal_pending
    assert _identities(allocator) == {"booking": "front_door"}
