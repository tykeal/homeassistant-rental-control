# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the lock-link reconcile and the runtime lock binding."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from typing import cast
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control import update_listener
from custom_components.rental_control.allocator.association_transactions import (
    AssociationChange,
)
from custom_components.rental_control.allocator.association_transactions import (
    AssociationTransaction,
)
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.const import CONF_CREATION_DATETIME
from custom_components.rental_control.const import CONF_LOCK_ENTRY
from custom_components.rental_control.const import CONF_PENDING_KEYMASTER_ENTRY_ID
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import UNSUB_LISTENERS
from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.coordinator_helpers import (
    coordinator_allocation_shell,
)
from custom_components.rental_control.coordinator_helpers import keymaster_version_issue
from custom_components.rental_control.coordinator_helpers.coordinator_allocation_shell import (  # noqa: E501
    CoordinatorAllocationMixin,
)
from custom_components.rental_control.coordinator_helpers.coordinator_setup_shell import (  # noqa: E501
    CoordinatorSetupMixin,
)
from custom_components.rental_control.coordinator_helpers.lock_link import (
    async_reconcile_lock_link,
)
from custom_components.rental_control.coordinator_helpers.lock_link import (
    lock_link_reconcile_needed,
)
from custom_components.rental_control.coordinator_helpers.lock_link import (
    pending_transactions,
)
from custom_components.rental_control.coordinator_helpers.lock_link import (
    slot_cache_confirmed,
)
from custom_components.rental_control.keymaster_runtime import (
    coordinator_code_publication_allowed,
)
from custom_components.rental_control.keymaster_runtime import derived_lock_name

_TX_OLD = "e" * 32
_TX_NEW = "a" * 32


def _verified(
    keymaster_entry_id: str = "km-a",
    *,
    copy: str | None = "Front Door",
    generation: int = 1,
    transaction_id: str = _TX_OLD,
) -> AssociationTuple:
    """Return a committed verified tuple."""
    return AssociationTuple(
        True,
        copy,
        keymaster_entry_id,
        generation,
        transaction_id,
        AssociationMode.VERIFIED,
    )


def _config(association: AssociationTuple, **extra: Any) -> dict[str, Any]:
    """Return entry data holding the tuple and its lock-name copy."""
    data: dict[str, Any] = {CONF_LOCK_ENTRY: association.legacy_lock_selection_raw}
    data.update(extra)
    return association.merge_into_config(data)


def _keymaster(
    entry_id: str = "km-a", lockname: str | None = "Front Door"
) -> SimpleNamespace:
    """Return a Keymaster config entry stand-in."""
    data = {} if lockname is None else {"lockname": lockname}
    return SimpleNamespace(entry_id=entry_id, domain="keymaster", data=data)


def _coordinator(
    config: dict[str, Any], *keymaster_entries: SimpleNamespace, **attrs: Any
) -> SimpleNamespace:
    """Return a coordinator double bound like setup binds a real one."""
    by_id = {entry.entry_id: entry for entry in keymaster_entries}
    hass = SimpleNamespace(
        data={}, config_entries=SimpleNamespace(async_get_entry=by_id.get)
    )
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=SimpleNamespace(entry_id="rc-1", data=config),
        keymaster_runtime_enabled=True,
    )
    CoordinatorSetupMixin._init_lock_binding(
        cast(Any, coordinator), config, cast(Any, hass)
    )
    for key, value in attrs.items():
        setattr(coordinator, key, value)
    return coordinator


def test_bound_verified_coordinator_publishes_codes() -> None:
    """A coordinator bound to its current link publishes codes."""
    coordinator = _coordinator(_config(_verified()), _keymaster())

    assert coordinator.lockname == "front_door"
    assert coordinator_code_publication_allowed(coordinator)


@pytest.mark.parametrize("copy", (None, "", "Stale Copy"))
def test_linked_entry_binds_the_derived_name_whatever_its_copy(
    copy: str | None,
) -> None:
    """A missing, blank or mismatched copy never names the runtime lock."""
    config = _config(_verified(copy=copy))

    coordinator = _coordinator(config, _keymaster(lockname="Back Door"))

    assert coordinator.lockname == "back_door"
    assert config[CONF_LOCK_ENTRY] == copy


async def test_linked_entry_with_stale_copy_loads_without_a_commit(
    hass: HomeAssistant,
) -> None:
    """Binding the derived name at load writes nothing to the entry."""
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-1", data=_config(_verified(copy="Stale Copy"))
    )
    entry.add_to_hass(hass)
    before = dict(entry.data)

    result = await async_reconcile_lock_link(hass, cast(Any, entry))

    assert not result.committed
    assert dict(entry.data) == before


def test_blank_keymaster_name_withholds_codes() -> None:
    """A linked Keymaster entry without a name cannot publish codes."""
    coordinator = _coordinator(_config(_verified()), _keymaster(lockname="  "))

    assert coordinator.lockname is None
    assert not coordinator_code_publication_allowed(coordinator)


def test_unreloaded_rename_withholds_codes() -> None:
    """A rename that has not reloaded yet withholds codes."""
    keymaster = _keymaster()
    coordinator = _coordinator(_config(_verified()), keymaster)

    keymaster.data = {"lockname": "Back Door"}

    assert not coordinator_code_publication_allowed(coordinator)


def test_pending_keymaster_link_withholds_codes() -> None:
    """A deferred link withholds codes until it commits."""
    config = _config(_verified())
    coordinator = _coordinator(config, _keymaster())

    coordinator.config_entry.data = {**config, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-b"}

    assert not coordinator_code_publication_allowed(coordinator)


def test_link_changed_since_setup_withholds_codes() -> None:
    """A committed switch withholds codes until the reload rebinds."""
    coordinator = _coordinator(_config(_verified()), _keymaster(), _keymaster("km-b"))

    coordinator.config_entry.data = _config(
        _verified("km-b", generation=2, transaction_id=_TX_NEW)
    )

    assert not coordinator_code_publication_allowed(coordinator)


def test_pending_heal_withholds_codes() -> None:
    """Codes stay withheld while lock records wait for a heal."""
    coordinator = _coordinator(
        _config(_verified()), _keymaster(), lock_link_heal_pending=True
    )

    assert not coordinator_code_publication_allowed(coordinator)


@pytest.mark.parametrize(("renamed", "submitted"), ((True, False), (False, True)))
async def test_reconciliation_submits_nothing_after_an_unreloaded_rename(
    monkeypatch: pytest.MonkeyPatch, renamed: bool, submitted: bool
) -> None:
    """A cycle between a rename and its reload never reaches the allocator."""
    keymaster = _keymaster()
    coordinator = _coordinator(
        _config(_verified()), keymaster, _entry_id="rc-1", event_overrides=None
    )
    if renamed:
        keymaster.data = {"lockname": "Back Door"}
    forget = MagicMock()
    monkeypatch.setattr(
        coordinator_allocation_shell.allocation_failure, "forget", forget
    )

    await CoordinatorAllocationMixin._run_reconciliation(cast(Any, coordinator), [])

    assert forget.called is submitted


def _loaded_entry(
    hass: HomeAssistant, at_setup: AssociationTuple, data: dict[str, Any], **kw: Any
) -> tuple[MockConfigEntry, MagicMock]:
    """Add a loaded entry whose coordinator was set up with ``at_setup``."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="rc-1", data=data, **kw)
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.created = "2026-01-01T00:00:00+00:00"
    coordinator.lock_link_at_setup = at_setup
    coordinator.lock_link_rebind_scheduled = False
    coordinator.update_config = AsyncMock()
    coordinator._store = SimpleNamespace(async_remove=AsyncMock())
    hass.data[DOMAIN] = {
        entry.entry_id: {COORDINATOR: coordinator, UNSUB_LISTENERS: []}
    }
    return entry, coordinator


@pytest.mark.parametrize("with_option_change", (False, True))
async def test_update_listener_reloads_on_a_lock_switch(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, with_option_change: bool
) -> None:
    """A switched link reloads instead of updating the coordinator in place."""
    switched = _verified("km-b", generation=2, transaction_id=_TX_NEW)
    data = _config(switched, name="Rental", **{CONF_CREATION_DATETIME: "old"})
    options = {**data, "refresh_frequency": 7} if with_option_change else {}
    entry, coordinator = _loaded_entry(hass, _verified(), data, options=options)
    store = coordinator._store
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)

    await update_listener(hass, entry)

    reload.assert_called_once_with(entry.entry_id)
    coordinator.update_config.assert_not_awaited()
    store.async_remove.assert_awaited_once()
    assert coordinator._store is None
    assert entry.options == {}
    assert AssociationTuple.from_config(entry.data) == switched
    if with_option_change:
        assert entry.data["refresh_frequency"] == 7
        assert entry.data[CONF_CREATION_DATETIME] == coordinator.created


async def test_update_listener_ignores_a_recommit_of_the_same_lock(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A data-only write for the same lock keeps the listener inert."""
    data = _config(_verified(generation=2, transaction_id=_TX_NEW))
    entry, coordinator = _loaded_entry(hass, _verified(), data)
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)

    await update_listener(hass, entry)

    reload.assert_not_called()
    coordinator._store.async_remove.assert_not_awaited()


async def test_keymaster_rename_reloads_each_linked_entry_once_per_name(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename reloads its linked entry once, without looping or committing."""
    keymaster = MockConfigEntry(
        domain="keymaster", entry_id="km-a", data={"lockname": "Front Door"}
    )
    keymaster.add_to_hass(hass)
    rc_entry = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-1", data=_config(_verified())
    )
    rc_entry.add_to_hass(hass)
    rc_entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    coordinator = SimpleNamespace(lockname="front_door")
    hass.data[DOMAIN] = {rc_entry.entry_id: {COORDINATOR: coordinator}}
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    before = dict(rc_entry.data)
    tracker = keymaster_version_issue.KeymasterVersionIssueTracker(hass)
    tracker._rc_entry_ids.add(rc_entry.entry_id)
    try:
        hass.config_entries.async_update_entry(
            keymaster, data={"lockname": "Back Door"}
        )
        await hass.async_block_till_done()
        reload.assert_called_once_with(rc_entry.entry_id)

        hass.config_entries.async_update_entry(keymaster, title="Still Back Door")
        hass.config_entries.async_update_entry(rc_entry, title="Rental reloaded")
        await hass.async_block_till_done()
        reload.assert_called_once_with(rc_entry.entry_id)

        coordinator.lockname = "back_door"
        hass.config_entries.async_update_entry(
            keymaster, data={"lockname": "Side Door"}
        )
        await hass.async_block_till_done()
        assert reload.call_count == 2
    finally:
        tracker.stop()

    assert dict(rc_entry.data) == before


async def test_rename_during_setup_reloads_once_the_entry_loads(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename skipped mid-setup reloads the entry once it has loaded."""
    keymaster = MockConfigEntry(
        domain="keymaster", entry_id="km-a", data={"lockname": "Front Door"}
    )
    keymaster.add_to_hass(hass)
    rc_entry = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-1", data=_config(_verified())
    )
    rc_entry.add_to_hass(hass)
    rc_entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
    hass.data[DOMAIN] = {
        rc_entry.entry_id: {COORDINATOR: SimpleNamespace(lockname="front_door")}
    }
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    tracker = keymaster_version_issue.KeymasterVersionIssueTracker(hass)
    tracker._rc_entry_ids.add(rc_entry.entry_id)
    try:
        hass.config_entries.async_update_entry(
            keymaster, data={"lockname": "Back Door"}
        )
        await hass.async_block_till_done()
        reload.assert_not_called()

        rc_entry._async_set_state(hass, ConfigEntryState.LOADED, None)
        await hass.async_block_till_done()
        reload.assert_called_once_with(rc_entry.entry_id)

        hass.config_entries.async_update_entry(rc_entry, title="Rental loaded")
        await hass.async_block_till_done()
        reload.assert_called_once_with(rc_entry.entry_id)
    finally:
        tracker.stop()


def _transaction(*changes: AssociationChange) -> AssociationTransaction:
    """Build one transaction carrying the given tuple changes."""
    return AssociationTransaction(_TX_NEW, 2, _TX_OLD, changes)


def _store(entry_tuples: dict[str, AssociationTuple], *txs: Any) -> SimpleNamespace:
    """Return a READY protected store whose chain holds the transactions."""
    return SimpleNamespace(
        authorization_state=ProtectionAuthorizationState.READY,
        loaded_result=SimpleNamespace(
            state=ProtectionLoadState.VALID_V2,
            transaction_id=_TX_NEW,
            generation=2,
            data={"pending_config": [tx.to_record() for tx in txs]},
        ),
        association_for_entry=entry_tuples.get,
    )


async def test_scoped_replay_ignores_a_deleted_entry_in_the_chain(
    hass: HomeAssistant,
) -> None:
    """A deleted entry named in the chain cannot block another's replay."""
    old = _verified()
    new = _verified("km-b", generation=2, transaction_id=_TX_NEW)
    gone_old = _verified("km-c", copy="Gone Door")
    gone_new = _verified("km-d", copy="Gone Door", generation=2, transaction_id=_TX_NEW)
    entry = MockConfigEntry(domain=DOMAIN, entry_id="rc-1", data=_config(old))
    entry.add_to_hass(hass)
    tx = _transaction(
        AssociationChange("rc-1", old, new),
        AssociationChange("rc-gone", gone_old, gone_new),
    )
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: _store({"rc-1": new}, tx)}

    result = await async_reconcile_lock_link(hass, cast(Any, entry))

    assert result.committed
    assert AssociationTuple.from_config(entry.data) == new


@pytest.mark.parametrize(
    ("state", "reloads"),
    ((ConfigEntryState.LOADED, True), (ConfigEntryState.SETUP_IN_PROGRESS, False)),
)
async def test_refresh_time_commit_rebinds_the_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    state: ConfigEntryState,
    reloads: bool,
) -> None:
    """A commit during a refresh reloads now or once setup registers."""
    old = _verified()
    new = _verified("km-b", generation=2, transaction_id=_TX_NEW)
    entry = MockConfigEntry(domain=DOMAIN, entry_id="rc-1", data=_config(old))
    entry.add_to_hass(hass)
    entry._async_set_state(hass, state, None)
    hass.data[DOMAIN] = {
        PROTECTED_REGISTRY_STORE: _store(
            {"rc-1": new}, _transaction(AssociationChange("rc-1", old, new))
        )
    }
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    coordinator = SimpleNamespace(
        lock_link_reload_pending=False, lock_link_heal_pending=False
    )

    result = await async_reconcile_lock_link(hass, cast(Any, entry), coordinator)

    assert result.committed
    assert reload.called is reloads
    assert coordinator.lock_link_reload_pending is not reloads


async def test_update_listener_rebinds_once_and_survives_a_cache_failure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed cache removal still reloads, and repeat signals do not."""
    data = _config(_verified("km-b", generation=2, transaction_id=_TX_NEW))
    entry, coordinator = _loaded_entry(hass, _verified(), data)
    coordinator._store.async_remove.side_effect = OSError("disk")
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)

    await update_listener(hass, entry)
    await update_listener(hass, entry)

    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.parametrize(
    ("keymaster_entry_id", "lock_name", "kept"),
    (("km-a", "Front Door", True), ("km-b", "Back Door", False)),
)
async def test_lock_link_rebind_keeps_the_slot_cache_only_for_the_same_lock(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    keymaster_entry_id: str,
    lock_name: str,
    kept: bool,
) -> None:
    """Confirming a legacy lock keeps a pending clear; a switch drops it."""
    legacy = AssociationTuple(
        True, "Front Door", None, 0, None, AssociationMode.LEGACY_UNRESOLVED
    )
    base = {
        "name": "Rental",
        "url": "https://example.com/calendar.ics",
        "timezone": "UTC",
        "checkin": "16:00",
        "checkout": "11:00",
        "start_slot": 10,
        "max_events": 2,
        "days": 90,
        "verify_ssl": True,
        CONF_CREATION_DATETIME: "2026-01-01T00:00:00+00:00",
    }
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-1", data=_config(legacy, **base)
    )
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)
    assert coordinator.lock_key == "front_door"
    await coordinator.async_load_slot_store()
    coordinator._slot_mappings["mappings"]["cancelled"] = {
        "slot": 10,
        "status": "occupied",
        "missing_count": 3,
        "missing_stay_pending_clear": True,
    }
    await coordinator._async_save_slot_store_impl()

    confirmed = AssociationTuple(
        True, lock_name, keymaster_entry_id, 1, _TX_NEW, AssociationMode.VERIFIED
    )
    hass.config_entries.async_update_entry(entry, data=_config(confirmed, **base))
    hass.data[DOMAIN] = {
        entry.entry_id: {COORDINATOR: coordinator, UNSUB_LISTENERS: []}
    }
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", MagicMock())
    await update_listener(hass, entry)

    reloaded = RentalControlCoordinator(hass, entry)
    assert reloaded.lock_key == keymaster_entry_id
    await reloaded.async_load_slot_store()
    mapping = reloaded._slot_mappings["mappings"].get("cancelled")
    if kept:
        assert mapping is not None
        assert mapping["missing_count"] == 3
        assert mapping["missing_stay_pending_clear"] is True
    else:
        assert mapping is None


def test_slot_cache_confirm_evidence_fails_closed(hass: HomeAssistant) -> None:
    """Only a committed same-lock confirm explains a legacy-keyed cache."""
    legacy = AssociationTuple(
        True, "Front Door", None, 0, None, AssociationMode.LEGACY_UNRESOLVED
    )
    current = _verified("km-a", transaction_id=_TX_NEW)
    confirm = _transaction(AssociationChange("rc-1", legacy, current))
    other = _transaction(AssociationChange("rc-2", legacy, current))

    def confirmed(store: Any, cache_key: str | None = "front_door") -> bool:
        """Ask whether the store proves the cache is for the confirmed lock."""
        hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}
        return slot_cache_confirmed(hass, "rc-1", cache_key, "km-a")

    assert confirmed(_store({"rc-1": current}, confirm))
    assert not confirmed(_store({"rc-1": current}, confirm), None)
    assert not confirmed(None)
    assert not confirmed(_store({}, confirm))
    assert not confirmed(_store({"rc-1": current}, other))


def test_damaged_pending_chain_is_not_replayed() -> None:
    """A missing or unreadable chain proves nothing."""
    assert pending_transactions(cast(Any, SimpleNamespace(data={}))) is None
    assert (
        pending_transactions(
            cast(Any, SimpleNamespace(data={"pending_config": [{"bad": 1}]}))
        )
        is None
    )


async def test_store_tuple_without_a_chain_is_not_replayed(
    hass: HomeAssistant,
) -> None:
    """A store tuple the chain cannot prove leaves the entry alone."""
    old = _verified()
    new = _verified("km-b", generation=2, transaction_id=_TX_NEW)
    entry = MockConfigEntry(domain=DOMAIN, entry_id="rc-1", data=_config(old))
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: _store({"rc-1": new})}

    result = await async_reconcile_lock_link(hass, cast(Any, entry))

    assert not result.committed
    assert AssociationTuple.from_config(entry.data) == old


def test_reconcile_is_needed_only_for_a_pending_link_or_heal() -> None:
    """Refreshes reconcile only while a link or heal is outstanding."""
    config = _config(_verified())
    coordinator = _coordinator(config, _keymaster())

    assert not lock_link_reconcile_needed(coordinator)
    coordinator.lock_link_heal_pending = True
    assert lock_link_reconcile_needed(coordinator)
    coordinator.lock_link_heal_pending = False
    coordinator.config_entry.data = {**config, CONF_PENDING_KEYMASTER_ENTRY_ID: "km-b"}
    assert lock_link_reconcile_needed(coordinator)


async def test_keymaster_rename_skips_unrelated_entries(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blank names, other locks and unloaded entries never reload."""
    keymaster = MockConfigEntry(
        domain="keymaster", entry_id="km-a", data={"lockname": "Front Door"}
    )
    keymaster.add_to_hass(hass)
    other = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-other", data=_config(_verified("km-b"))
    )
    other.add_to_hass(hass)
    other._async_set_state(hass, ConfigEntryState.LOADED, None)
    unloaded = MockConfigEntry(
        domain=DOMAIN, entry_id="rc-unloaded", data=_config(_verified())
    )
    unloaded.add_to_hass(hass)
    hass.data[DOMAIN] = {
        "rc-other": {COORDINATOR: SimpleNamespace(lockname="front_door")},
        "rc-unloaded": {COORDINATOR: SimpleNamespace(lockname="front_door")},
    }
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    tracker = keymaster_version_issue.KeymasterVersionIssueTracker(hass)
    tracker._rc_entry_ids.update({"rc-other", "rc-unloaded", "rc-missing"})
    try:
        hass.config_entries.async_update_entry(keymaster, data={"lockname": " "})
        hass.config_entries.async_update_entry(
            keymaster, data={"lockname": "Back Door"}
        )
        await hass.async_block_till_done()
    finally:
        tracker.stop()

    reload.assert_not_called()


def test_derived_lock_name_without_config_entries_uses_the_copy() -> None:
    """A hass without config entries cannot resolve the linked name."""
    config = _config(_verified(copy="Front Door"))

    assert derived_lock_name(SimpleNamespace(), config) == "Front Door"
    assert derived_lock_name(None, config) == "Front Door"
