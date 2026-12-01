# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify migration, restart evidence, and unknown-state issuance boundaries."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from typing import cast

from aioresponses import aioresponses
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.association_references import (
    association_references_for_snapshot,
)
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.models import ReissuePreviewRequest
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.registry import AllocationRegistry
from custom_components.rental_control.allocator.registry_snapshot import (
    serialize_exclusion_snapshots,
)
from custom_components.rental_control.config_flow_helpers.association import (
    apply_association_selection,
)
from custom_components.rental_control.const import ALLOCATOR
from custom_components.rental_control.const import CONF_ASSOCIATION_ATTEST_SAME_LOCK
from custom_components.rental_control.const import CONF_ASSOCIATION_ENTRY_CHOICE
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.const import CONF_LOCK_ENTRY
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import LOCK_MANAGER
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import STORE_CODE_REGISTRY_KEY
from custom_components.rental_control.coordinator_helpers import keymaster_version_issue
from custom_components.rental_control.migrations import async_migrate_entry

from tests.fixtures import calendar_data
from tests.integration.test_lock_link_transition import _LEGACY_FRONT
from tests.integration.test_lock_link_transition import E
from tests.integration.test_lock_link_transition import _owner
from tests.integration.test_lock_link_transition import _seed
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer


class _UnknownStore:
    """Represent an installed but untrusted protective registry."""

    async def async_wait_for_commit_completion(self) -> bool:
        """Decline authorization while the evidence state is unknown."""
        return False

    def operation_snapshot_ready(self) -> bool:
        """Keep allocation paths fail-closed."""
        return False


async def test_v10_upgrade_preserves_legacy_choices_and_unrelated_settings(
    hass,
) -> None:
    """Migration advances schema without guessing any Keymaster identity."""
    data = {
        CONF_LOCK_ENTRY: "Front Door",
        "name": "Rental",
        "start_slot": "20",
        "max_events": "4",
        "days": "3",
        "code_length": 6,
        "excluded_slots": [{"slot": 23, "reason": "unreadable"}],
        "operator_note": "keep exactly",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Rental",
        entry_id="migration-rc",
        version=10,
        data=data,
        options={"existing_option": "unchanged"},
    )
    entry.add_to_hass(hass)
    original = deepcopy(dict(entry.data))

    assert await async_migrate_entry(hass, entry)
    assert entry.version == 11
    assert dict(entry.data) == original
    assert dict(entry.options) == {"existing_option": "unchanged"}
    association = AssociationTuple.from_config(entry.data)
    assert association is not None
    assert association.mode is AssociationMode.LEGACY_UNRESOLVED
    assert association.verified_keymaster_entry_id is None

    assert await async_migrate_entry(hass, entry)
    assert entry.version == 11
    assert dict(entry.data) == original


async def test_migration_restart_preserves_active_claim_holds_and_exclusions(
    hass, tmp_path
) -> None:
    """Migration and uncertain restart retain acknowledged safety evidence."""
    storage = tmp_path / ".storage"
    coordinator, store, _entity_ids = await _setup_verified_consumer(hass, storage)
    entry = coordinator.config_entry
    result = store.loaded_result
    assert (
        result is not None and result.data is not None and result.generation is not None
    )
    association = store.association_for_entry(entry.entry_id)
    assert association is not None
    references = association_references_for_snapshot(result.data, entry.entry_id)
    assert references
    excluded = [{"slot": 99, "reason": "prior unreadable slot"}]
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_EXCLUDED_SLOTS: excluded},
    )
    exclusion_snapshot = deepcopy(result.data)
    exclusion_snapshot.update(
        {
            "transaction_id": "d" * 32,
            "generation": result.generation + 1,
            "exclusions": serialize_exclusion_snapshots([entry]),
        }
    )
    exclusion_commit = await store.async_commit(
        {
            "version": 2,
            "minor_version": 1,
            "key": STORE_CODE_REGISTRY_KEY,
            "data": exclusion_snapshot,
        }
    )
    assert exclusion_commit.state is ProtectionLoadState.VALID_V2

    replacement = MockConfigEntry(
        domain=LOCK_MANAGER,
        title="Replacement Front Door",
        entry_id="replacement-keymaster",
        data={
            "lock_entity_id": "lock.replacement_front_door",
            "lockname": "Replacement Front Door",
        },
    )
    replacement.add_to_hass(hass)
    replacement._async_set_state(hass, ConfigEntryState.LOADED, None)
    await apply_association_selection(
        SimpleNamespace(hass=hass, config_entry=entry),
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: replacement.entry_id,
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
        },
    )

    committed = store.loaded_result
    assert committed is not None and committed.data is not None
    protected_data = deepcopy(committed.data)
    holds = protected_data["holds"]
    assert len(holds) == 1
    hold = holds[0]
    assert hold["kind"] == "association_rebind"
    assert hold["rc_entry_id"] == entry.entry_id
    assert hold["original_km_entry_id"] == association.verified_keymaster_entry_id
    assert hold["selected_keymaster_entry_id"] == replacement.entry_id
    assert hold["claim_references"] == list(references)
    assert protected_data["exclusions"] == serialize_exclusion_snapshots([entry])
    assert protected_data["ledger"]["records"][0]["owners"][0]["entry_id"] == (
        entry.entry_id
    )
    assert set(hold) == {
        "kind",
        "hold_id",
        "rc_entry_id",
        "original_km_entry_id",
        "selected_keymaster_entry_id",
        "claim_references",
        "transaction_id",
        "generation",
    }

    legacy_data = {
        CONF_LOCK_ENTRY: "Front Door",
        "name": "Consumer test",
        "start_slot": "21",
        "max_events": "1",
        "excluded_slots": excluded,
        "operator_note": "keep through restart",
    }
    hass.config_entries.async_update_entry(entry, data=legacy_data, version=10)
    assert await async_migrate_entry(hass, entry)
    assert entry.version == 11
    assert dict(entry.data) == legacy_data

    restarted = ProtectedRegistryStore(hass, asyncio.Lock(), storage_dir=storage)
    loaded = await restarted.async_load()
    assert loaded.state is ProtectionLoadState.VALID_V2
    assert loaded.data is not None
    assert loaded.data == protected_data
    assert (
        loaded.data["ledger"]["code_ref_salt"]
        == protected_data["ledger"]["code_ref_salt"]
    )

    registry_bytes = (storage / STORE_CODE_REGISTRY_KEY).read_bytes()
    uncertain_restart = ProtectedRegistryStore(
        hass, asyncio.Lock(), storage_dir=storage
    )
    uncertain_restart.mark_external_restore_suspected()
    uncertain = await uncertain_restart.async_load()
    assert uncertain.state is ProtectionLoadState.PROTECTIVE_UNKNOWN
    assert (
        uncertain_restart.authorization_state
        is ProtectionAuthorizationState.PROTECTIVE_UNKNOWN
    )
    blocked_commit = await uncertain_restart.async_commit(
        {
            "version": 2,
            "minor_version": 1,
            "key": STORE_CODE_REGISTRY_KEY,
            "data": protected_data,
        }
    )
    assert blocked_commit.state is ProtectionLoadState.PROTECTIVE_UNKNOWN
    assert (storage / STORE_CODE_REGISTRY_KEY).read_bytes() == registry_bytes
    assert uncertain_restart.loaded_result is None


async def test_same_name_recreated_entry_is_linked_as_a_new_lock(
    hass, tmp_path
) -> None:
    """A recreated same-name Keymaster entry links with no attestation step."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _LEGACY_FRONT},
        [("1111", _owner(E, "booking", "front_door", 3))],
    )
    hass.data[DOMAIN][ALLOCATOR] = allocator
    candidate = MockConfigEntry(
        domain=LOCK_MANAGER,
        title="Front Door",
        entry_id="km-recreated",
        data={"lockname": "Front Door", "lock_entity_id": "lock.front_door"},
    )
    candidate.add_to_hass(hass)
    entry = hass.config_entries.async_get_entry(E)
    assert entry is not None

    result = await apply_association_selection(
        SimpleNamespace(hass=hass, config_entry=entry),
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: candidate.entry_id,
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: "Front Door",
        },
    )

    assert not result.errors
    linked = AssociationTuple.from_config(entry.data)
    assert linked is not None
    assert linked.mode is AssociationMode.VERIFIED
    assert linked.verified_keymaster_entry_id == candidate.entry_id
    assert {
        owner.identity_key: owner.lockname
        for record in allocator._registry.records.values()
        for owner in record.owners
    } == {"booking": candidate.entry_id}
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert loaded.data["pending_config"]


async def test_protective_unknown_blocks_lockless_issue_and_existing_code_reuse(
    hass,
) -> None:
    """A current protective-unknown snapshot cannot allocate or reuse codes."""
    allocator = DoorCodeAllocator(hass)
    saves: list[object] = []
    allocator._store = cast(Any, SimpleNamespace(async_save=saves.append))
    hass.data.setdefault(DOMAIN, {})[PROTECTED_REGISTRY_STORE] = _UnknownStore()
    registry = AllocationRegistry(code_ref_salt="migration-test-salt")
    existing = AllocationRequest(
        entry_id="lockless-entry",
        identity_key="existing-stay",
        preferred_code="2718",
        code_length=4,
        lockname=None,
        slot=None,
    )
    record = registry.allocate(
        existing,
        "2718",
        AllocationOrigin.PREFERRED,
        "existing-code-reference",
        "2026-11-21T00:00:00+00:00",
    )
    allocator._registry = registry
    before_records = deepcopy(allocator._registry.records)
    before_index = dict(allocator._registry.by_identity)
    request = CycleRequest(
        observation=CycleObservation(
            entry_id="lockless-entry",
            lockname=None,
            managed_slots=frozenset(),
            observed_codes={},
            unreadable_slots=frozenset(),
        ),
        adoptions=[],
        rekeys=[],
        allocations=[
            existing,
            AllocationRequest(
                entry_id="lockless-entry",
                identity_key="new-stay",
                preferred_code="3141",
                code_length=4,
                lockname=None,
                slot=None,
            ),
        ],
        active_keys={"existing-stay", "new-stay"},
    )

    result = await allocator.async_resolve_cycle(request)

    assert set(result.allocated) == {"existing-stay", "new-stay"}
    assert all(
        allocation.code is None and allocation.reason == "protective_unknown"
        for allocation in result.allocated.values()
    )
    assert result.adopted == {}
    assert not result.released.released
    assert allocator._registry.records == before_records
    assert allocator._registry.by_identity == before_index
    assert saves == []

    assert record.code == "2718"

    direct_allocation = await allocator.async_allocate(existing)
    assert direct_allocation.code is None
    assert direct_allocation.reason == "protective_unknown"
    adopted = await allocator.async_adopt(
        AdoptionRequest(
            entry_id="lockless-entry",
            identity_key="observed-stay",
            code="1618",
            code_length=4,
            lockname="Front Door",
            slot=20,
        )
    )
    assert adopted.code is None
    assert adopted.reason == "protective_unknown"
    preview = await allocator.async_preview_reissue(
        ReissuePreviewRequest(
            entry_id="lockless-entry",
            identity_key="existing-stay",
            preferred_code="2718",
            code_length=4,
            lockname=None,
            slot=None,
        )
    )
    assert preview.replacement_code is None
    assert preview.reason == "protective_unknown"
    assert not await allocator.async_rekey("existing-stay", "renamed-stay")

    swept = await allocator.async_sweep(request.observation, active_keys=set())
    assert not swept.released
    assert [(item.identity_key, item.reason) for item in swept.retained] == [
        ("existing-stay", "protective_unknown")
    ]
    removed = await allocator.async_mark_entry_removed("lockless-entry")
    assert not removed.released
    assert [(item.identity_key, item.reason) for item in removed.retained] == [
        ("existing-stay", "protective_unknown")
    ]
    cleanup = await allocator.async_clear_orphans(set(), [])
    assert not cleanup.cleared
    assert [(item.identity_key, item.reason) for item in cleanup.retained] == [
        ("existing-stay", "protective_unknown")
    ]
    assert allocator._registry.records == before_records
    assert allocator._registry.by_identity == before_index
    assert saves == []


async def test_protective_unknown_allows_lockless_setup_and_calendar_display(hass):
    """Current-version lockless setup and calendar refresh remain available."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Calendar Only",
        entry_id="calendar-only-protective-unknown",
        version=11,
        unique_id="calendar-only-protective-unknown",
        data={
            "name": "Calendar Only",
            "url": "https://example.com/calendar.ics",
            "timezone": "America/New_York",
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 10,
            "max_events": 3,
            "days": 90,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": False,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
        },
        options={"refresh_frequency": 5},
    )
    hass.data.setdefault(DOMAIN, {})[PROTECTED_REGISTRY_STORE] = _UnknownStore()
    entry.add_to_hass(hass)

    with aioresponses() as mock_session:
        mock_session.get(
            "https://example.com/calendar.ics",
            status=200,
            body=calendar_data.AIRBNB_ICS_CALENDAR,
            repeat=True,
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    allocator = hass.data[DOMAIN][ALLOCATOR]
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    assert coordinator.data is not None
    assert not allocator._registry.records


async def test_repair_fix_flow_links_the_selected_lock_and_clears_issue(
    hass, tmp_path
) -> None:
    """The Repair Fix links a legacy entry and records move to the lock ID."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _LEGACY_FRONT},
        [("1111", _owner(E, "booking", "front_door", 3))],
    )
    hass.data[DOMAIN][ALLOCATOR] = allocator
    MockConfigEntry(
        domain=LOCK_MANAGER,
        title="Front Door",
        entry_id="km-front",
        data={"lockname": "Front Door", "lock_entity_id": "lock.front_door"},
    ).add_to_hass(hass)
    entry = hass.config_entries.async_get_entry(E)
    assert entry is not None
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    issue_id = f"{keymaster_version_issue.ASSOCIATION_ISSUE_PREFIX}{E}"
    keymaster_version_issue._report_entry_repairs(
        hass,
        keymaster_version_issue.ASSOCIATION_ISSUE_PREFIX,
        "keymaster_association_repair",
        {E},
    )
    try:
        assert await async_setup_component(hass, "repairs", {})
        hass.config.components.add(DOMAIN)
        manager = hass.data["repairs"]["flow_manager"]
        result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "associate"

        result = await manager.async_configure(
            result["flow_id"], {CONF_ASSOCIATION_ENTRY_CHOICE: "km-front"}
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        linked = AssociationTuple.from_config(entry.data)
        assert linked is not None
        assert linked.mode is AssociationMode.VERIFIED
        assert linked.verified_keymaster_entry_id == "km-front"
        assert [
            owner.lockname
            for record in allocator._registry.records.values()
            for owner in record.owners
        ] == ["km-front"]
        assert async_get_issue_registry(hass).async_get_issue(DOMAIN, issue_id) is None
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
    finally:
        entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
