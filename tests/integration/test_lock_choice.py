# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the single Keymaster lock field across create, Options and load."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.config_flow_helpers.association import (
    PREVIOUS_LOCK_NOTIFICATION_PREFIX,
)
from custom_components.rental_control.config_flow_helpers.association import (
    apply_lock_choice,
)
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import ASSOCIATION_CHOICE_DECIDE_LATER
from custom_components.rental_control.const import ASSOCIATION_CHOICE_LOCKLESS
from custom_components.rental_control.const import CONF_ASSOCIATION_ENTRY_CHOICE
from custom_components.rental_control.const import CONF_GENERATE
from custom_components.rental_control.const import CONF_LOCK_ENTRY
from custom_components.rental_control.const import CONF_PENDING_KEYMASTER_ENTRY_ID
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import LOCK_MANAGER
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers.keymaster_version_issue import (
    KeymasterVersionIssueTracker,
)
from custom_components.rental_control.coordinator_helpers.lock_link import (
    async_reconcile_lock_link,
)

from tests.integration.test_lock_link_transition import _LEGACY_FRONT
from tests.integration.test_lock_link_transition import E
from tests.integration.test_lock_link_transition import _lockless
from tests.integration.test_lock_link_transition import _owner
from tests.integration.test_lock_link_transition import _seed
from tests.integration.test_lock_link_transition import _verified

_NOTIFY = (
    "custom_components.rental_control.config_flow_helpers.association.async_create"
)
_CREATE_INPUT: dict[str, Any] = {
    "name": "New Rental",
    "url": "https://example.com/calendar.ics",
    "verify_ssl": True,
    "refresh_frequency": 2,
    "timezone": "UTC",
    "checkin": "16:00",
    "checkout": "11:00",
    "days": 365,
    "max_events": 5,
    "start_slot": 10,
    "code_length": 4,
    "code_generation": "Start/End Date",
    "should_update_code": True,
}


def _keymaster(
    hass: Any,
    entry_id: str,
    title: str,
    lockname: str,
    *,
    disabled_by: ConfigEntryDisabler | None = None,
) -> MockConfigEntry:
    """Add one Keymaster config entry."""
    entry = MockConfigEntry(
        domain=LOCK_MANAGER,
        title=title,
        data={"lockname": lockname},
        entry_id=entry_id,
        disabled_by=disabled_by,
    )
    entry.add_to_hass(hass)
    return entry


async def _seeded(
    hass: Any,
    tmp_path: Path,
    association: AssociationTuple,
    owners: list[tuple[str, Any]] | None = None,
) -> tuple[DoorCodeAllocator, ProtectedRegistryStore, Any]:
    """Seed one RC entry with its registry state and expose its allocator."""
    allocator, store = await _seed(hass, tmp_path, {E: association}, owners or [])
    hass.data[DOMAIN][ALLOCATOR] = allocator
    entry = hass.config_entries.async_get_entry(E)
    assert entry is not None
    return allocator, store, entry


async def _choose(
    hass: Any, entry: Any, choice: str, **other: Any
) -> tuple[dict[str, Any], dict[str, str], MagicMock]:
    """Submit one lock choice and return the saved fields, errors and notices."""
    with patch(_NOTIFY) as notify:
        result = await apply_lock_choice(
            SimpleNamespace(hass=hass, config_entry=entry),
            {**other, CONF_ASSOCIATION_ENTRY_CHOICE: choice},
        )
    return result.user_input, result.errors, notify


def _tuple(entry: Any) -> AssociationTuple:
    """Return the entry's committed lock link."""
    association = AssociationTuple.from_config(entry.data)
    assert association is not None
    return association


def _owner_locks(allocator: DoorCodeAllocator) -> dict[str, str | None]:
    """Return each tracked booking's lock key."""
    return {
        owner.identity_key: owner.lockname
        for record in allocator._registry.records.values()
        for owner in record.owners
    }


async def _create(hass: Any, choice: str | None) -> dict[str, Any]:
    """Run the create flow with setup stubbed out and return the result."""
    submitted = dict(_CREATE_INPUT)
    if choice is not None:
        submitted[CONF_ASSOCIATION_ENTRY_CHOICE] = choice
    with (
        patch(
            "custom_components.rental_control.config_flow_helpers.validation."
            "validate_url",
            return_value=None,
        ),
        patch("custom_components.rental_control.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}, data=submitted
        )
        await hass.async_block_till_done()
    return dict(result)


async def test_create_with_a_lock_keeps_it_for_first_load(hass) -> None:
    """A chosen lock is stored as a pending link with its lock-name copy."""
    _keymaster(hass, "km-front", "Front Door", "front_door")

    result = await _create(hass, "km-front")

    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_PENDING_KEYMASTER_ENTRY_ID] == "km-front"
    assert data[CONF_LOCK_ENTRY] == "front_door"
    assert data[CONF_GENERATE] is True
    assert CONF_ASSOCIATION_ENTRY_CHOICE not in data


async def test_create_calendar_only_stores_no_lock(hass) -> None:
    """Calendar-only stores no lock with or without Keymaster installed."""
    first = await _create(hass, None)
    _keymaster(hass, "km-front", "Front Door", "front_door")
    _CREATE_INPUT["name"] = "Second Rental"
    try:
        second = await _create(hass, ASSOCIATION_CHOICE_LOCKLESS)
    finally:
        _CREATE_INPUT["name"] = "New Rental"

    for result in (first, second):
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert CONF_LOCK_ENTRY not in result["data"]
        assert CONF_PENDING_KEYMASTER_ENTRY_ID not in result["data"]
        assert CONF_GENERATE not in result["data"]


async def test_create_refuses_a_disabled_keymaster_entry(hass) -> None:
    """A disabled Keymaster entry cannot be chosen for a new entry."""
    _keymaster(
        hass,
        "km-off",
        "Front Door",
        "front_door",
        disabled_by=ConfigEntryDisabler.USER,
    )

    result = await _create(hass, "km-off")

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "keymaster_entry_disabled"}


async def test_first_load_links_the_pending_choice(hass, tmp_path) -> None:
    """The first load links the chosen lock and drops the pending key."""
    _allocator, store, entry = await _seeded(hass, tmp_path, _LEGACY_FRONT)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-front"}
    )

    reconcile = await async_reconcile_lock_link(hass, entry)
    await hass.async_block_till_done()

    assert reconcile.committed
    linked = _tuple(entry)
    assert linked.mode is AssociationMode.VERIFIED
    assert linked.verified_keymaster_entry_id == "km-front"
    assert CONF_PENDING_KEYMASTER_ENTRY_ID not in entry.data
    assert store.association_for_entry(E) == linked

    again = await async_reconcile_lock_link(hass, entry)
    assert not again.committed
    assert _tuple(entry) == linked


async def test_first_load_links_a_keymaster_removed_since_create(
    hass, tmp_path
) -> None:
    """A chosen lock removed before the first load is still linked (FR-017)."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _LEGACY_FRONT)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-gone"}
    )

    await async_reconcile_lock_link(hass, entry)
    await hass.async_block_till_done()

    assert _tuple(entry).verified_keymaster_entry_id == "km-gone"
    assert CONF_PENDING_KEYMASTER_ENTRY_ID not in entry.data


async def test_stale_pending_key_is_dropped(hass, tmp_path) -> None:
    """A pending key left on an already-linked entry changes nothing."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _verified("km-front"))
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-back"}
    )

    reconcile = await async_reconcile_lock_link(hass, entry)
    await hass.async_block_till_done()

    assert not reconcile.committed
    assert _tuple(entry) == _verified("km-front")
    assert CONF_PENDING_KEYMASTER_ENTRY_ID not in entry.data


async def test_upgrade_confirm_keeps_codes_and_unrelated_options(
    hass, tmp_path
) -> None:
    """Confirming an upgraded entry's lock keeps its codes with no notice."""
    allocator, _store, entry = await _seeded(
        hass,
        tmp_path,
        _LEGACY_FRONT,
        [("1111", _owner(E, "booking", "front_door", 3))],
    )
    _keymaster(hass, "km-front", "Front Door", "Front Door")

    saved, errors, notify = await _choose(hass, entry, "km-front", days=30)

    assert errors == {}
    assert saved == {"days": 30}
    assert _tuple(entry).verified_keymaster_entry_id == "km-front"
    assert _owner_locks(allocator) == {"booking": "km-front"}
    notify.assert_not_called()


async def test_decide_later_keeps_the_upgrade_unlinked(hass, tmp_path) -> None:
    """Decide later saves the other options and leaves the link alone."""
    allocator, store, entry = await _seeded(
        hass,
        tmp_path,
        _LEGACY_FRONT,
        [("1111", _owner(E, "booking", "front_door", 3))],
    )
    before = store.loaded_result

    saved, errors, notify = await _choose(
        hass, entry, ASSOCIATION_CHOICE_DECIDE_LATER, days=30
    )

    assert errors == {}
    assert saved == {"days": 30}
    assert _tuple(entry) == _LEGACY_FRONT
    assert store.loaded_result == before
    assert _owner_locks(allocator) == {"booking": "front_door"}
    notify.assert_not_called()


async def test_switch_releases_tracking_and_notifies_once(hass, tmp_path) -> None:
    """Moving to another lock releases tracking and posts exactly one notice."""
    allocator, _store, entry = await _seeded(
        hass,
        tmp_path,
        _verified("km-front"),
        [("1111", _owner(E, "booking", "km-front", 3))],
    )
    _keymaster(hass, "km-front", "Front Door", "front_door")
    _keymaster(hass, "km-back", "Back Door", "back_door")

    with patch("homeassistant.core.ServiceRegistry.async_call") as service_call:
        _saved, errors, notify = await _choose(hass, entry, "km-back")

    assert errors == {}
    linked = _tuple(entry)
    assert linked.verified_keymaster_entry_id == "km-back"
    assert linked.legacy_lock_selection_raw == "back_door"
    assert _owner_locks(allocator) == {}
    service_call.assert_not_called()
    notify.assert_called_once()
    assert notify.call_args.kwargs["notification_id"] == (
        f"{PREVIOUS_LOCK_NOTIFICATION_PREFIX}{E}"
    )
    message = notify.call_args.args[1]
    assert "Back Door" in message and "Front Door" in message


async def test_upgrade_to_a_different_lock_is_a_switch(hass, tmp_path) -> None:
    """An upgraded entry moved to an unrelated lock is told the codes stay."""
    allocator, _store, entry = await _seeded(
        hass,
        tmp_path,
        _LEGACY_FRONT,
        [("1111", _owner(E, "booking", "front_door", 3))],
    )
    _keymaster(hass, "km-back", "Back Door", "back_door")

    _saved, errors, notify = await _choose(hass, entry, "km-back")

    assert errors == {}
    assert _tuple(entry).verified_keymaster_entry_id == "km-back"
    assert _owner_locks(allocator) == {}
    notify.assert_called_once()


async def test_remove_lock_then_registry_is_not_blocked(hass, tmp_path) -> None:
    """A lock removed from an entry leaves it calendar-only and unblocked."""
    allocator, _store, entry = await _seeded(
        hass,
        tmp_path,
        _verified("km-front"),
        [("1111", _owner(E, "booking", "km-front", 3))],
    )
    _keymaster(hass, "km-front", "Front Door", "front_door")

    _saved, errors, notify = await _choose(hass, entry, ASSOCIATION_CHOICE_LOCKLESS)

    assert errors == {}
    assert _tuple(entry).mode is AssociationMode.EXPLICIT_LOCKLESS
    assert CONF_LOCK_ENTRY not in entry.data
    assert _owner_locks(allocator) == {}
    notify.assert_called_once()
    reconcile = await async_reconcile_lock_link(hass, entry)
    assert not reconcile.committed
    assert not reconcile.heal_pending


async def test_add_a_lock_to_a_calendar_only_entry(hass, tmp_path) -> None:
    """Adding a lock to a calendar-only entry posts no notice."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _lockless())
    _keymaster(hass, "km-front", "Front Door", "front_door")

    _saved, errors, notify = await _choose(hass, entry, "km-front")

    assert errors == {}
    assert _tuple(entry).verified_keymaster_entry_id == "km-front"
    assert entry.data[CONF_LOCK_ENTRY] == "front_door"
    notify.assert_not_called()


async def test_unchanged_save_writes_nothing(hass, tmp_path) -> None:
    """Saving the current lock commits no transaction and posts no notice."""
    _allocator, store, entry = await _seeded(hass, tmp_path, _verified("km-front"))
    _keymaster(hass, "km-front", "Front Door", "front_door")
    before = store.loaded_result

    saved, errors, notify = await _choose(hass, entry, "km-front", days=30)

    assert errors == {}
    assert saved == {"days": 30}
    assert store.loaded_result == before
    notify.assert_not_called()


async def test_newly_chosen_disabled_lock_is_refused(hass, tmp_path) -> None:
    """A disabled Keymaster entry is shown but cannot be newly chosen."""
    _allocator, store, entry = await _seeded(hass, tmp_path, _lockless())
    _keymaster(
        hass,
        "km-off",
        "Front Door",
        "front_door",
        disabled_by=ConfigEntryDisabler.USER,
    )
    before = store.loaded_result

    _saved, errors, _notify = await _choose(hass, entry, "km-off")

    assert errors == {"base": "keymaster_entry_disabled"}
    assert store.loaded_result == before
    assert _tuple(entry) == _lockless()


async def test_unloaded_keymaster_entry_can_be_chosen(hass, tmp_path) -> None:
    """An enabled Keymaster entry that is not loaded is still a valid lock."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _lockless())
    keymaster = _keymaster(hass, "km-front", "Front Door", "front_door")
    assert keymaster.state is config_entries.ConfigEntryState.NOT_LOADED

    _saved, errors, _notify = await _choose(hass, entry, "km-front")

    assert errors == {}
    assert _tuple(entry).verified_keymaster_entry_id == "km-front"


async def test_removed_or_disabled_current_lock_saves_unchanged(hass, tmp_path) -> None:
    """Keeping a current lock that is gone or disabled still saves (FR-006a)."""
    _allocator, store, entry = await _seeded(hass, tmp_path, _verified("km-front"))
    before = store.loaded_result

    _saved, removed_errors, _notify = await _choose(hass, entry, "km-front", days=9)
    _keymaster(
        hass,
        "km-front",
        "Front Door",
        "front_door",
        disabled_by=ConfigEntryDisabler.USER,
    )
    _saved, disabled_errors, _notify = await _choose(hass, entry, "km-front")

    assert removed_errors == {} and disabled_errors == {}
    assert store.loaded_result == before
    assert _tuple(entry) == _verified("km-front")


async def test_store_not_ready_refuses_only_lock_changes(hass, tmp_path) -> None:
    """Without the registry a lock change fails but other options still save."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _verified("km-front"))
    _keymaster(hass, "km-back", "Back Door", "back_door")
    hass.data[DOMAIN].pop(PROTECTED_REGISTRY_STORE)

    _saved, changed, _notify = await _choose(hass, entry, "km-back")
    saved, unchanged, _notify = await _choose(hass, entry, "km-front", days=30)

    assert changed == {"base": "association_unavailable"}
    assert unchanged == {}
    assert saved == {"days": 30}
    assert _tuple(entry) == _verified("km-front")


async def test_change_to_an_unloaded_entry_applies_on_next_load(hass, tmp_path) -> None:
    """A change to a not-loaded entry commits now and stays on next load."""
    _allocator, store, entry = await _seeded(hass, tmp_path, _lockless())
    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED
    _keymaster(hass, "km-front", "Front Door", "front_door")

    _saved, errors, _notify = await _choose(hass, entry, "km-front")
    reconcile = await async_reconcile_lock_link(hass, entry)

    assert errors == {}
    assert store.association_for_entry(E) == _tuple(entry)
    assert _tuple(entry).verified_keymaster_entry_id == "km-front"
    assert not reconcile.committed


async def test_pending_link_raises_no_upgrade_repair(hass, tmp_path) -> None:
    """An entry waiting to link its chosen lock is not treated as an upgrade."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _LEGACY_FRONT)
    tracker = KeymasterVersionIssueTracker(hass)
    tracker._rc_entry_ids.add(E)
    hass.data[DOMAIN][E] = {}
    entry.mock_state(hass, config_entries.ConfigEntryState.LOADED)

    _selected, upgrade, _invalid, _removed = tracker._collect_entry_issues(
        hass.data[DOMAIN]
    )
    assert upgrade == {E}

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-front"}
    )
    _selected, upgrade, _invalid, _removed = tracker._collect_entry_issues(
        hass.data[DOMAIN]
    )
    assert upgrade == set()
