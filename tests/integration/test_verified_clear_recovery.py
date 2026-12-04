# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify durable clear fences survive restart without changing their target."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control import util
from custom_components.rental_control.allocator.association_evidence import (
    AssociationRebindHold,
)
from custom_components.rental_control.allocator.association_references import (
    association_references_for_snapshot,
)
from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.association_transactions import (
    AssociationTransaction,
)
from custom_components.rental_control.allocator.associations import AssociationChange
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.event_overrides_helpers import shell_apply_clear
from custom_components.rental_control.keymaster_identity import (
    build_capability_identity,
)
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.keymaster_lifecycle import (
    start_keymaster_lifecycle,
)
from custom_components.rental_control.keymaster_lifecycle import (
    stop_keymaster_lifecycle,
)
from custom_components.rental_control.keymaster_operations import (
    async_prepare_verified_operation_intent,
)
from custom_components.rental_control.keymaster_operations import (
    async_resolve_verified_clear_fence,
)

from tests.fixtures.keymaster_releases import KEYMASTER_TARGETS
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _OWNER_IDENTITY
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import (
    _register_recording_services,
)
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer

_RELEASES = KEYMASTER_TARGETS
_CLEAR_PROPERTIES = (
    f"button.code_slots:{_SLOT}.reset",
    f"text.code_slots:{_SLOT}.name",
    f"text.code_slots:{_SLOT}.pin",
)
_KM_B_ENTRY_ID = "replacement-keymaster-b"
_REBIND_TX = "d" * 32


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_clear_fence_is_original_entry_and_slot_scoped_across_restart(
    hass,
    tmp_path: Path,
    release: str,
) -> None:
    """A recreated/reselected target cannot resolve A's pending clear."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)

    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    allocator = get_allocator(hass)
    assert allocator is not None
    owner_record = allocator._registry.record_for_identity(_OWNER_IDENTITY)
    assert owner_record is not None
    owner = next(
        item for item in owner_record.owners if item.identity_key == _OWNER_IDENTITY
    )
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None

    observation_from_b = CycleObservation(
        entry_id=_RC_ENTRY_ID,
        lockname=owner.lockname,
        managed_slots=frozenset({_SLOT}),
        observed_codes={},
        unreadable_slots=frozenset(),
        keymaster_entry_id=_KM_B_ENTRY_ID,
        keymaster_generation=lifecycle.generation,
    )
    assert (
        allocator._release_guard_reason(
            owner_record, [owner], [observation_from_b], refresh_observed=False
        )
        == "unverifiable_original_keymaster"
    )
    observation_from_a = replace(
        observation_from_b,
        keymaster_entry_id=lifecycle.keymaster_entry_id,
    )
    assert (
        allocator._release_guard_reason(
            owner_record, [owner], [observation_from_a], refresh_observed=False
        )
        is None
    )
    clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert clear is not None
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    pending = [
        fence
        for fence in loaded.data["pending_fences"]
        if fence["fence_type"] == "pending_clear"
    ]
    assert len(pending) == 1
    assert pending[0]["original_km_entry_id"] == clear.keymaster_entry_id
    assert pending[0]["slot"] == _SLOT
    assert not await async_resolve_verified_clear_fence(
        replace(clear, lifecycle_generation=clear.lifecycle_generation + 1)
    )
    reset_entity_id = entity_ids[f"button.code_slots:{_SLOT}.reset"]
    er.async_get(hass).async_update_entity(
        reset_entity_id, disabled_by=RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert not await async_resolve_verified_clear_fence(clear)

    km_b_entry = MockConfigEntry(
        domain="keymaster",
        title="Replacement lock",
        entry_id=_KM_B_ENTRY_ID,
        data={"lock_entity_id": "lock.selected_physical_lock"},
    )
    km_b_entry.add_to_hass(hass)
    km_b_entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    old_association = store.association_for_entry(_RC_ENTRY_ID)
    assert old_association is not None
    new_association = AssociationTuple(
        legacy_lock_selection_present=old_association.legacy_lock_selection_present,
        legacy_lock_selection_raw=old_association.legacy_lock_selection_raw,
        verified_keymaster_entry_id=_KM_B_ENTRY_ID,
        association_generation=old_association.association_generation + 1,
        association_transaction_id=_REBIND_TX,
        mode=AssociationMode.VERIFIED,
    )
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    references = association_references_for_snapshot(loaded.data, _RC_ENTRY_ID)
    assert references
    transaction_generation = loaded.generation + 1
    rebind = AssociationTransaction(
        transaction_id=_REBIND_TX,
        generation=transaction_generation,
        predecessor_transaction_id=loaded.transaction_id,
        changes=(
            AssociationChange(
                _RC_ENTRY_ID,
                old_association,
                new_association,
                references,
            ),
        ),
        retained_holds=(
            AssociationRebindHold(
                hold_id="e" * 32,
                rc_entry_id=_RC_ENTRY_ID,
                original_km_entry_id=clear.keymaster_entry_id,
                selected_keymaster_entry_id=_KM_B_ENTRY_ID,
                claim_references=references,
                transaction_id=_REBIND_TX,
                generation=transaction_generation,
            ),
        ),
    )
    rebind_result = await store.async_commit_association(rebind)
    assert rebind_result.state is ProtectionLoadState.VALID_V2
    hass.config_entries.async_update_entry(
        coordinator.config_entry,
        data=new_association.merge_into_config(coordinator.config_entry.data),
    )
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()
    assert (
        allocator._release_guard_reason(
            owner_record, [owner], [observation_from_b], refresh_observed=False
        )
        == "unverifiable_original_keymaster"
    )
    assert not await async_resolve_verified_clear_fence(
        replace(clear, keymaster_entry_id=_KM_B_ENTRY_ID)
    )
    rebound = store.loaded_result
    assert rebound is not None and rebound.data is not None
    hold = rebound.data["holds"][-1]
    assert hold["kind"] == "association_rebind"
    assert hold["original_km_entry_id"] == clear.keymaster_entry_id
    assert any(
        fence["fence_id"] == pending[0]["fence_id"]
        and fence["original_km_entry_id"] == clear.keymaster_entry_id
        for fence in rebound.data["pending_fences"]
    )

    # Neither a replacement config entry nor another slot can resolve A's
    # durable fence, even when the intent's other fields remain intact.
    assert not await async_resolve_verified_clear_fence(
        replace(clear, keymaster_entry_id="replacement-km-entry")
    )
    assert not await async_resolve_verified_clear_fence(replace(clear, slot=_SLOT + 1))
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        fence["fence_id"] == pending[0]["fence_id"]
        for fence in loaded.data["pending_fences"]
    )
    assert events == []

    # Reload only the durable store and selected lifecycle. A restored intent
    # is evidence to retain, not a command to replay reset hardware.
    restarted_store = ProtectedRegistryStore(
        hass, allocator._lock, storage_dir=tmp_path / ".storage"
    )
    restarted = await restarted_store.async_load()
    assert restarted.state is ProtectionLoadState.VALID_V2
    domain_data = hass.data[DOMAIN]
    domain_data[PROTECTED_REGISTRY_STORE] = restarted_store
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()

    assert events == []
    loaded = restarted_store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        fence["fence_id"] == pending[0]["fence_id"]
        and fence["original_km_entry_id"] == clear.keymaster_entry_id
        and fence["slot"] == _SLOT
        for fence in loaded.data["pending_fences"]
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_reused_entity_ids_cannot_resolve_original_entry_fence(
    hass,
    tmp_path: Path,
    release: str,
) -> None:
    """A's pending clear cannot follow the same entity IDs into entry B."""
    _coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert clear is not None

    replacement = MockConfigEntry(
        domain="keymaster",
        title="Recreated physical lock",
        entry_id=_KM_B_ENTRY_ID,
        data={"lock_entity_id": "lock.selected_physical_lock"},
    )
    replacement.add_to_hass(hass)
    replacement._async_set_state(hass, ConfigEntryState.LOADED, None)
    registry = er.async_get(hass)
    for property_key in _CLEAR_PROPERTIES:
        old_entity_id = entity_ids[property_key]
        old_registry_entry = registry.async_get(old_entity_id)
        assert old_registry_entry is not None
        registry.async_remove(old_entity_id)
        hass.states.async_remove(old_entity_id)
        identity = build_capability_identity(_KM_B_ENTRY_ID, property_key, generation=1)
        assert identity is not None
        replacement_registry_entry = registry.async_get_or_create(
            identity.domain,
            identity.platform,
            identity.unique_id,
            suggested_object_id=old_entity_id.split(".", maxsplit=1)[1],
            config_entry=replacement,
        )
        assert replacement_registry_entry.entity_id == old_entity_id
        hass.states.async_set(old_entity_id, "")
    await hass.async_block_till_done()

    assert not await async_resolve_verified_clear_fence(clear)
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        fence["fence_id"] == clear.fence_id
        and fence["original_km_entry_id"] == clear.keymaster_entry_id
        for fence in loaded.data["pending_fences"]
    )
    assert not any(
        tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize(
    "interruption",
    (
        "before_provider_dispatch",
        "during_provider_call",
        "after_provider_before_confirmation",
        "after_local_confirmation_before_resolution",
    ),
)
async def test_interrupted_clear_never_replays_restored_intent(
    hass,
    tmp_path: Path,
    release: str,
    interruption: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both hardware-call interruption boundaries retain fences without retry."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    allocator = get_allocator(hass)
    assert allocator is not None
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    hass.services.async_remove("button", "press")
    provider_entered = asyncio.Event()
    confirmation_sleep_entered = asyncio.Event()
    dispatch_entered = asyncio.Event()

    async def interruptible_provider(call) -> None:
        """Hold actual verified dispatch at the requested failure boundary."""
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
        assert any(
            fence["fence_type"] == "pending_clear"
            and fence["original_km_entry_id"] == allocation.keymaster_entry_id
            for fence in loaded.data["pending_fences"]
        )
        events.append({"entity_id": call.data["entity_id"], "service": "press"})
        provider_entered.set()
        if interruption == "after_provider_before_confirmation":
            hass.states.async_set(
                entity_ids[f"text.code_slots:{_SLOT}.name"], "unknown"
            )
            hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "unknown")
            return
        if interruption == "after_local_confirmation_before_resolution":
            hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "")
            hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "")
            return
        await asyncio.Event().wait()

    hass.services.async_register("button", "press", interruptible_provider)
    original_deps = util._keymaster_deps
    if interruption == "before_provider_dispatch":

        async def pause_before_dispatch(*_args, **_kwargs):
            """Pause after durable fencing but before the provider call begins."""
            dispatch_entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            coordinator.event_overrides._module,
            "async_fire_clear_code",
            pause_before_dispatch,
        )

    async def pause_confirmation(_delay: float) -> None:
        """Pause after successful provider return but before local resolution."""
        confirmation_sleep_entered.set()
        await asyncio.Event().wait()

    if interruption == "after_provider_before_confirmation":
        monkeypatch.setattr(
            util,
            "_keymaster_deps",
            lambda: replace(original_deps(), sleep=pause_confirmation),
        )
    elif interruption == "after_local_confirmation_before_resolution":
        original_resolver = shell_apply_clear.async_resolve_verified_clear_fence

        async def pause_resolution(intent, **kwargs):
            """Pause after provider-local confirmation before durable tombstone."""
            confirmation_sleep_entered.set()
            await asyncio.Event().wait()
            return await original_resolver(intent, **kwargs)

        monkeypatch.setattr(
            shell_apply_clear, "async_resolve_verified_clear_fence", pause_resolution
        )

        async def immediate_sleep(_delay: float) -> None:
            """Reach the local-confirmation boundary without waiting."""
            return None

        monkeypatch.setattr(
            util,
            "_keymaster_deps",
            lambda: replace(original_deps(), sleep=immediate_sleep),
        )
    now = datetime.now(UTC)
    coordinator.event_overrides._overrides[_SLOT] = (
        coordinator.event_overrides._override_dict(
            "2718", "Guest", now + timedelta(hours=1), now + timedelta(hours=2)
        )
    )

    clear_task = asyncio.create_task(
        coordinator.event_overrides._apply_clear(
            coordinator,
            _SLOT,
            owner_identity_key=_OWNER_IDENTITY,
        )
    )
    if interruption == "before_provider_dispatch":
        await dispatch_entered.wait()
    else:
        await provider_entered.wait()
    if interruption != "during_provider_call":
        if interruption != "before_provider_dispatch":
            await confirmation_sleep_entered.wait()
    clear_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await clear_task

    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        fence["fence_type"] == "pending_clear"
        and fence["original_km_entry_id"] == allocation.keymaster_entry_id
        and fence["slot"] == _SLOT
        for fence in loaded.data["pending_fences"]
    )
    expected_provider_calls = int(interruption != "before_provider_dispatch")
    assert len(events) == expected_provider_calls

    restarted_store = ProtectedRegistryStore(
        hass, allocator._lock, storage_dir=tmp_path / ".storage"
    )
    restarted = await restarted_store.async_load()
    assert restarted.state is ProtectionLoadState.VALID_V2
    hass.data[DOMAIN][PROTECTED_REGISTRY_STORE] = restarted_store
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()
    assert len(events) == expected_provider_calls
    restarted_result = restarted_store.loaded_result
    assert restarted_result is not None and restarted_result.data is not None
    assert any(
        fence["fence_type"] == "pending_clear"
        and fence["original_km_entry_id"] == allocation.keymaster_entry_id
        for fence in restarted_result.data["pending_fences"]
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_failed_provider_clear_with_empty_text_keeps_owner_and_fence(
    hass,
    tmp_path: Path,
    release: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local empty text after a failed provider call cannot release ownership."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    allocator = get_allocator(hass)
    assert allocator is not None
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    hass.services.async_remove("button", "press")

    async def fail_after_local_empty(call) -> None:
        """Fail provider reset although Keymaster text is already empty."""
        events.append({"service": "reset_failed", "entity_id": call.data["entity_id"]})
        hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "")
        hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "")
        raise HomeAssistantError("synthetic provider failure")

    hass.services.async_register("button", "press", fail_after_local_empty)
    original_deps = util._keymaster_deps

    async def immediate_sleep(_delay: float) -> None:
        """Skip retry waiting while retaining the real clear flow."""
        return None

    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=immediate_sleep),
    )
    now = datetime.now(UTC)
    coordinator.event_overrides._overrides[_SLOT] = (
        coordinator.event_overrides._override_dict(
            "2718", "Guest", now + timedelta(hours=1), now + timedelta(hours=2)
        )
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        owner_identity_key=_OWNER_IDENTITY,
    )

    assert result.failed or result.unconfirmed
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    references = ledger_allocation_references(
        loaded.data, _RC_ENTRY_ID, _OWNER_IDENTITY
    )
    assert references is not None
    assert any(
        fence["fence_type"] == "allocation" and fence["owner_ref"] == references[0]
        for fence in loaded.data["pending_fences"]
    )
    assert not any(
        tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    owner_refs = ledger_allocation_references(
        loaded.data, _RC_ENTRY_ID, _OWNER_IDENTITY
    )
    assert owner_refs is not None
    assert any(
        fence["fence_type"] == "allocation" and fence["owner_ref"] == owner_refs[0]
        for fence in loaded.data["pending_fences"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None
    assert events and events[-1]["service"] == "reset_failed"

    restarted_store = ProtectedRegistryStore(
        hass, allocator._lock, storage_dir=tmp_path / ".storage"
    )
    restarted = await restarted_store.async_load()
    assert restarted.state is ProtectionLoadState.VALID_V2
    hass.data[DOMAIN][PROTECTED_REGISTRY_STORE] = restarted_store
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()
    assert len(events) == 1
    restarted_result = restarted_store.loaded_result
    assert restarted_result is not None and restarted_result.data is not None
    assert any(
        fence["fence_type"] == "pending_clear"
        and fence["original_km_entry_id"] == allocation.keymaster_entry_id
        and fence["slot"] == _SLOT
        for fence in restarted_result.data["pending_fences"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_native_none_publication_confirms_local_clear_not_pin_ownership(
    hass,
    tmp_path: Path,
    release: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native empty publication resolves clear evidence, not PIN ownership."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(
        hass, store, entity_ids, events, reset_clears_state=False
    )
    allocator = get_allocator(hass)
    assert allocator is not None
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    hass.services.async_remove("button", "press")

    async def reset_to_native_none(call) -> None:
        """Publish the state Keymaster uses for its native ``None`` value."""
        entity_id = call.data["entity_id"]
        events.append({"service": "reset_native_none", "entity_id": entity_id})
        hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "unknown")
        hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "unknown")

    hass.services.async_register("button", "press", reset_to_native_none)
    original_deps = util._keymaster_deps

    async def immediate_sleep(_delay: float) -> None:
        """Skip retry waiting while retaining the real clear flow."""
        return None

    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=immediate_sleep),
    )
    now = datetime.now(UTC)
    coordinator.event_overrides._overrides[_SLOT] = (
        coordinator.event_overrides._override_dict(
            "2718", "Guest", now + timedelta(hours=1), now + timedelta(hours=2)
        )
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        owner_identity_key=_OWNER_IDENTITY,
    )

    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert result.confirmed, (
        result,
        lifecycle.generation if lifecycle else None,
        events,
        hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.name"]),
        hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.pin"]),
    )
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        tombstone["resolution_kind"] == "clear_confirmed"
        and tombstone["original_km_entry_id"] == allocation.keymaster_entry_id
        for tombstone in loaded.data["tombstones"]
    )
    references = ledger_allocation_references(
        loaded.data, _RC_ENTRY_ID, _OWNER_IDENTITY
    )
    assert references is not None
    assert any(
        fence["fence_type"] == "allocation" and fence["owner_ref"] == references[0]
        for fence in loaded.data["pending_fences"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None
    dispatched_count = len(events)

    restarted_store = ProtectedRegistryStore(
        hass, allocator._lock, storage_dir=tmp_path / ".storage"
    )
    restarted = await restarted_store.async_load()
    assert restarted.state is ProtectionLoadState.VALID_V2
    hass.data[DOMAIN][PROTECTED_REGISTRY_STORE] = restarted_store
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()

    assert len(events) == dispatched_count
    restarted_result = restarted_store.loaded_result
    assert restarted_result is not None and restarted_result.data is not None
    assert any(
        tombstone["resolution_kind"] == "clear_confirmed"
        and tombstone["original_km_entry_id"] == allocation.keymaster_entry_id
        for tombstone in restarted_result.data["tombstones"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_same_identity_rename_resolves_existing_clear_fence(
    hass,
    tmp_path: Path,
    release: str,
) -> None:
    """A fresh A capability mapping can resolve, but never replay, its fence."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert clear is not None

    registry = er.async_get(hass)
    renamed: dict[str, str] = {}
    renamed_text_properties = (
        f"text.code_slots:{_SLOT}.name",
        f"text.code_slots:{_SLOT}.pin",
    )
    for property_key in renamed_text_properties:
        old_entity_id = entity_ids[property_key]
        domain, _, property_name = property_key.partition(".")
        new_entity_id = (
            f"{domain}.same_identity_renamed_{_SLOT}_"
            f"{property_name.rsplit('.', maxsplit=1)[-1]}"
        )
        registry.async_update_entity(old_entity_id, new_entity_id=new_entity_id)
        renamed[property_key] = new_entity_id
    await hass.async_block_till_done()
    hass.states.async_set(renamed[f"text.code_slots:{_SLOT}.name"], "")
    hass.states.async_set(renamed[f"text.code_slots:{_SLOT}.pin"], "")
    await hass.async_block_till_done()

    refreshed = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert refreshed is not None
    assert refreshed.keymaster_entry_id == clear.keymaster_entry_id
    assert refreshed.fence_id == clear.fence_id
    assert (
        refreshed.entity_id(f"text.code_slots:{_SLOT}.name")
        == renamed[f"text.code_slots:{_SLOT}.name"]
    )
    assert await async_resolve_verified_clear_fence(refreshed)
    assert events == []

    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        tombstone["fence_id"] == clear.fence_id
        and tombstone["original_km_entry_id"] == clear.keymaster_entry_id
        and tombstone["slot"] == _SLOT
        and tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    allocator = get_allocator(hass)
    assert allocator is not None
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_live_native_none_resolves_pending_fence_without_reset(
    hass,
    tmp_path: Path,
    release: str,
) -> None:
    """Resolve local clear bookkeeping for live empty text without replay."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(
        hass, store, entity_ids, events, reset_clears_state=False
    )
    allocator = get_allocator(hass)
    assert allocator is not None
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "unknown")
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "unknown")
    await hass.async_block_till_done()
    pending_clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert pending_clear is not None

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        preflight_read=True,
    )

    assert result.confirmed
    assert events == []
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        tombstone["fence_id"] == pending_clear.fence_id
        and tombstone["original_km_entry_id"] == allocation.keymaster_entry_id
        and tombstone["slot"] == _SLOT
        and tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    references = ledger_allocation_references(
        loaded.data, _RC_ENTRY_ID, _OWNER_IDENTITY
    )
    assert references is not None
    assert any(
        fence["fence_type"] == "allocation" and fence["owner_ref"] == references[0]
        for fence in loaded.data["pending_fences"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_restart_resolves_live_native_none_without_reset_replay(
    hass,
    tmp_path: Path,
    release: str,
) -> None:
    """A loaded, non-restored unknown entity resolves the original fence."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(
        hass, store, entity_ids, events, reset_clears_state=False
    )
    allocator = get_allocator(hass)
    assert allocator is not None
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    for property_name in ("name", "pin"):
        entity_id = entity_ids[f"text.code_slots:{_SLOT}.{property_name}"]
        hass.states.async_set(entity_id, "unknown")
    await hass.async_block_till_done()
    for property_name in ("name", "pin"):
        state = hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.{property_name}"])
        assert state is not None
        assert state.state == "unknown"
        assert state.attributes.get("restored") is not True
    pending_clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )
    assert pending_clear is not None

    restarted_store = ProtectedRegistryStore(
        hass, allocator._lock, storage_dir=tmp_path / ".storage"
    )
    restarted = await restarted_store.async_load()
    assert restarted.state is ProtectionLoadState.VALID_V2
    hass.data[DOMAIN][PROTECTED_REGISTRY_STORE] = restarted_store
    stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    start_keymaster_lifecycle(hass, coordinator.config_entry, coordinator)
    await hass.async_block_till_done()

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        preflight_read=True,
    )

    assert result.confirmed
    assert events == []
    loaded = restarted_store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        tombstone["fence_id"] == pending_clear.fence_id
        and tombstone["original_km_entry_id"] == allocation.keymaster_entry_id
        and tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    references = ledger_allocation_references(
        loaded.data, _RC_ENTRY_ID, _OWNER_IDENTITY
    )
    assert references is not None
    assert any(
        fence["fence_type"] == "allocation" and fence["owner_ref"] == references[0]
        for fence in loaded.data["pending_fences"]
    )
    assert allocator._registry.record_for_identity(_OWNER_IDENTITY) is not None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
@pytest.mark.parametrize("property_name", ("name", "pin"))
@pytest.mark.parametrize("attribute", ("restored", "masked"))
async def test_nonlive_text_capability_cannot_authorize_pending_clear(
    hass,
    tmp_path: Path,
    release: str,
    property_name: str,
    attribute: str,
) -> None:
    """Restored or masked text is rejected by the real lifecycle resolver."""
    coordinator, _store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    text_id = entity_ids[f"text.code_slots:{_SLOT}.{property_name}"]
    hass.states.async_set(
        text_id,
        "Guest",
        attributes={attribute: True},
    )
    await hass.async_block_till_done()

    pending_clear = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=_CLEAR_PROPERTIES,
        fence_type="pending_clear",
    )

    assert pending_clear is None


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    "corruption",
    ("zero", "multiple", "wrong_slot", "wrong_entry", "unknown_identity"),
)
async def test_required_keymaster_identity_fails_closed(
    hass,
    tmp_path: Path,
    corruption: str,
) -> None:
    """Protected release requires exactly one current original-slot fence."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage"
    )
    intent = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert intent is not None
    allocator = get_allocator(hass)
    assert allocator is not None
    record = allocator._registry.record_for_identity(_OWNER_IDENTITY)
    assert record is not None
    owner = next(item for item in record.owners if item.identity_key == _OWNER_IDENTITY)
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None and lifecycle.current
    assert allocator._required_keymaster_identities([owner]) == {
        (_RC_ENTRY_ID, _OWNER_IDENTITY): (_KM_ENTRY_ID, lifecycle.generation)
    }
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    fences = loaded.data["pending_fences"]
    assert len(fences) == 1

    if corruption == "zero":
        fences.clear()
    elif corruption == "multiple":
        duplicate = deepcopy(fences[0])
        duplicate["fence_id"] = "f" * 32
        fences.append(duplicate)
    elif corruption == "wrong_slot":
        fences[0]["slot"] = _SLOT + 1
    elif corruption == "wrong_entry":
        fences[0]["original_km_entry_id"] = "different-keymaster-entry"
    else:
        stop_keymaster_lifecycle(hass, _RC_ENTRY_ID)

    required = allocator._required_keymaster_identities([owner])
    assert required == {(_RC_ENTRY_ID, _OWNER_IDENTITY): None}


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_reset_event_without_empty_local_state_retains_clear_fence(
    hass,
    tmp_path: Path,
    release: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful reset service event alone is not local-clear evidence."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release
    )
    events: list[dict[str, Any]] = []
    await _register_recording_services(
        hass, store, entity_ids, events, reset_clears_state=False
    )
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.name"], "Guest")
    hass.states.async_set(entity_ids[f"text.code_slots:{_SLOT}.pin"], "2718")
    await hass.async_block_till_done()
    allocation = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert allocation is not None
    original_deps = util._keymaster_deps

    async def immediate_sleep(_delay: float) -> None:
        """Skip retry waiting while retaining the actual reset path."""
        return None

    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=immediate_sleep),
    )
    now = datetime.now(UTC)
    coordinator.event_overrides._overrides[_SLOT] = (
        coordinator.event_overrides._override_dict(
            "2718", "Guest", now + timedelta(hours=1), now + timedelta(hours=2)
        )
    )

    result = await coordinator.event_overrides._apply_clear(
        coordinator,
        _SLOT,
        owner_identity_key=_OWNER_IDENTITY,
    )

    assert result.unconfirmed
    assert events and any(event["service"] == "press" for event in events)
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert any(
        fence["fence_type"] == "pending_clear"
        and fence["original_km_entry_id"] == allocation.keymaster_entry_id
        and fence["slot"] == _SLOT
        for fence in loaded.data["pending_fences"]
    )
    assert not any(
        tombstone["resolution_kind"] == "clear_confirmed"
        for tombstone in loaded.data["tombstones"]
    )
    assert hass.states.get(entity_ids[f"text.code_slots:{_SLOT}.pin"]).state == "2718"


async def _fenced_slot_with_unfenced_sibling(
    hass,
    tmp_path: Path,
    shared_code: bool = False,
    conflicting: bool = False,
    sibling_key: str = "superseded-booking",
) -> tuple[Any, Any, str, str, Callable[[dict[str, int]], CycleObservation]]:
    """Commit an unfenced second owner beside the fenced owner of ``_SLOT``.

    The sibling, keyed ``sibling_key``, holds the fenced owner's code
    when ``shared_code`` is set,
    and its code is also reserved by a lockless ``conflicting-booking``
    when ``conflicting`` is set.
    Returns the allocator, the protected store, the fenced owner's code,
    the sibling's code and a factory for observations of the slot.
    """
    from custom_components.rental_control.allocator.models import AllocationOrigin
    from custom_components.rental_control.allocator.models import AllocationOwner
    from custom_components.rental_control.allocator.registry_mutation import (
        async_commit_staged_registry,
    )
    from custom_components.rental_control.allocator.registry_mutation import (
        clone_allocator,
    )

    _coordinator, store, _entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage"
    )
    intent = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert intent is not None
    allocator = get_allocator(hass)
    assert allocator is not None
    live_code = allocator._registry.code_for_identity(_OWNER_IDENTITY)
    record = allocator._registry.record_for_identity(_OWNER_IDENTITY)
    assert live_code is not None and record is not None
    owner = next(item for item in record.owners if item.identity_key == _OWNER_IDENTITY)
    stale_code = (
        live_code
        if shared_code
        else str(int(live_code) + 1 if live_code[0] != "9" else 1).zfill(len(live_code))
    )
    now = datetime.now(UTC).isoformat()
    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    staged._registry.add_owner(
        stale_code,
        len(stale_code),
        AllocationOwner(
            entry_id=_RC_ENTRY_ID,
            identity_key=sibling_key,
            origin=AllocationOrigin.ADOPTED,
            lockname=owner.lockname,
            slot=_SLOT,
            lock_observed=True,
            first_seen=now,
            last_seen=now,
        ),
        staged.code_ref(stale_code),
        now,
    )
    if conflicting:
        staged._registry.add_owner(
            stale_code,
            len(stale_code),
            AllocationOwner(
                entry_id="conflicting-rc",
                identity_key="conflicting-booking",
                origin=AllocationOrigin.ADOPTED,
                first_seen=now,
                last_seen=now,
            ),
            staged.code_ref(stale_code),
            now,
        )
    added = await async_commit_staged_registry(allocator, baseline, staged)
    assert added.state is ProtectionLoadState.VALID_V2
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None

    def observe(codes: dict[str, int]) -> CycleObservation:
        """Return an observation of ``_SLOT`` presenting ``codes``."""
        return CycleObservation(
            entry_id=_RC_ENTRY_ID,
            lockname=owner.lockname,
            managed_slots=frozenset({_SLOT}),
            observed_codes=codes,
            unreadable_slots=frozenset(),
            keymaster_entry_id=_KM_ENTRY_ID,
            keymaster_generation=lifecycle.generation,
        )

    return allocator, store, live_code, stale_code, observe


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("live_booking_ends", [False, True])
async def test_sweep_commits_release_of_unfenced_owner_sharing_fenced_slot(
    hass,
    tmp_path: Path,
    live_booking_ends: bool,
) -> None:
    """A vanished second owner of a fenced slot is released through the store."""
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )

    (
        allocator,
        store,
        live_code,
        _stale,
        observe,
    ) = await _fenced_slot_with_unfenced_sibling(hass, tmp_path)
    observation = observe({} if live_booking_ends else {live_code: _SLOT})
    active = set() if live_booking_ends else {_OWNER_IDENTITY}

    unseen = await allocator.async_sweep(observation, active)
    released = await allocator.async_sweep(observation, active)

    assert unseen.released == []
    expected = {"superseded-booking"} | (
        {_OWNER_IDENTITY} if live_booking_ends else set()
    )
    assert {item.identity_key for item in released.released} == expected
    assert allocator._registry.code_for_identity("superseded-booking") is None
    assert allocator._registry.code_for_identity(_OWNER_IDENTITY) == (
        None if live_booking_ends else live_code
    )
    assert store.authorization_state is ProtectionAuthorizationState.READY
    loaded = store.loaded_result
    assert loaded is not None and loaded.state is ProtectionLoadState.VALID_V2
    assert len(loaded.data["pending_fences"]) == (0 if live_booking_ends else 1)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_commits_release_of_unfenced_owner_sharing_fenced_code(
    hass,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An inactive unfenced owner on the fenced owner's code retires provably."""
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )

    (
        allocator,
        store,
        live_code,
        _shared,
        observe,
    ) = await _fenced_slot_with_unfenced_sibling(hass, tmp_path, shared_code=True)
    observation = observe({live_code: _SLOT})

    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(observation, {_OWNER_IDENTITY})
        released |= {item.identity_key for item in report.released}

    assert released == {"superseded-booking"}
    assert allocator._registry.code_for_identity(_OWNER_IDENTITY) == live_code
    assert store.authorization_state is ProtectionAuthorizationState.READY
    loaded = store.loaded_result
    assert loaded is not None and loaded.state is ProtectionLoadState.VALID_V2
    assert len(loaded.data["pending_fences"]) == 1
    assert "Withheld a registry update" not in caplog.text


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("sibling_outlasts", ["active", "seen", "returning"])
async def test_fenced_owner_outlives_its_unfenced_sibling(
    hass,
    tmp_path: Path,
    sibling_outlasts: str,
) -> None:
    """The fenced owner stays until an outlasting unfenced sibling can go.

    When ``returning``, the sibling's code reappears on the slot after
    the sibling was already recorded as unseen.
    """
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )

    (
        allocator,
        store,
        live_code,
        stale_code,
        observe,
    ) = await _fenced_slot_with_unfenced_sibling(hass, tmp_path)
    if sibling_outlasts == "returning":
        report = await allocator.async_sweep(
            observe({live_code: _SLOT}), {_OWNER_IDENTITY}
        )
        assert report.released == []
    shown = sibling_outlasts in ("seen", "returning")
    lingering = observe({stale_code: _SLOT} if shown else {})
    active = {"superseded-booking"} if sibling_outlasts == "active" else set()

    for _ in range(3):
        report = await allocator.async_sweep(lingering, active)
        assert report.released == []
    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(observe({}), set())
        released |= {item.identity_key for item in report.released}

    assert released == {"superseded-booking", _OWNER_IDENTITY}
    assert allocator._registry.records == {}
    assert store.authorization_state is ProtectionAuthorizationState.READY
    loaded = store.loaded_result
    assert loaded is not None and loaded.state is ProtectionLoadState.VALID_V2
    assert loaded.data["pending_fences"] == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fenced_owner_outlives_a_sibling_held_by_conflict(
    hass,
    tmp_path: Path,
) -> None:
    """A sibling retained by a code conflict keeps its slot's fence."""
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )
    from custom_components.rental_control.allocator.registry_mutation import (
        async_commit_staged_registry,
    )
    from custom_components.rental_control.allocator.registry_mutation import (
        clone_allocator,
    )

    (
        allocator,
        store,
        live_code,
        _stale,
        observe,
    ) = await _fenced_slot_with_unfenced_sibling(hass, tmp_path, conflicting=True)
    unseen = await allocator.async_sweep(observe({live_code: _SLOT}), {_OWNER_IDENTITY})
    assert unseen.released == []
    retained: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(observe({}), set())
        retained |= {item.identity_key for item in report.retained}
        assert report.released == []
    assert retained == {"superseded-booking"}
    assert allocator._registry.code_for_identity(_OWNER_IDENTITY) == live_code

    baseline = deepcopy(allocator._registry)
    staged = clone_allocator(allocator)
    staged._registry.release("conflicting-booking")
    cleared = await async_commit_staged_registry(
        allocator,
        baseline,
        staged,
        authorize_owner_transition=lambda _before, _after: True,
    )
    assert cleared.state is ProtectionLoadState.VALID_V2
    released: set[str] = set()
    for _ in range(3):
        report = await allocator.async_sweep(observe({}), set())
        released |= {item.identity_key for item in report.released}

    assert released == {"superseded-booking", _OWNER_IDENTITY}
    assert allocator._registry.records == {}
    assert store.authorization_state is ProtectionAuthorizationState.READY
    loaded = store.loaded_result
    assert loaded is not None and loaded.state is ProtectionLoadState.VALID_V2
    assert loaded.data["pending_fences"] == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reissue_prefers_fenced_owner_over_same_code_alias(
    hass,
    tmp_path: Path,
) -> None:
    """A forced reissue targets the fenced owner, not its same-code alias.

    Re-homing the unfenced, lock-observed alias instead would release
    the fenced owner while renaming an owner whose release is unproven.
    """
    from custom_components.rental_control.allocator.models import ForcedReissueDirective
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )
    from custom_components.rental_control.allocator.reissue_state import (
        select_reissue_owner,
    )
    from custom_components.rental_control.allocator.sibling_fences import (
        stored_fence_holders,
    )

    alias_key = f"{_OWNER_IDENTITY}:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:{_SLOT}"
    (
        allocator,
        store,
        live_code,
        _shared,
        observe,
    ) = await _fenced_slot_with_unfenced_sibling(
        hass, tmp_path, shared_code=True, sibling_key=alias_key
    )
    observation = observe({live_code: _SLOT})
    directive = ForcedReissueDirective(
        _RC_ENTRY_ID, _OWNER_IDENTITY, observation.lockname, _SLOT
    )

    record, owner = select_reissue_owner(allocator, directive, [], observation)

    assert record is not None and record.code == live_code
    assert owner is not None and owner.identity_key == _OWNER_IDENTITY
    assert {item.identity_key for item in record.owners} == {
        _OWNER_IDENTITY,
        alias_key,
    }
    assert stored_fence_holders(hass, _RC_ENTRY_ID) == {_OWNER_IDENTITY}
    assert store.authorization_state is ProtectionAuthorizationState.READY


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("renamed", [False, True])
async def test_hand_edited_slot_codes_commit_through_the_store(
    hass,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    renamed: bool,
) -> None:
    """Editing a fenced slot twice and back keeps every code reserved and commits.

    When ``renamed``, the booking changes fingerprint while both edited
    codes are still reserved by observed aliases of the slot.
    """
    from custom_components.rental_control.allocator.models import AdoptionRequest
    from custom_components.rental_control.allocator.models import CycleRequest
    from custom_components.rental_control.allocator.models import (
        ProtectionAuthorizationState,
    )

    _coordinator, store, _entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage"
    )
    intent = await async_prepare_verified_operation_intent(
        hass,
        _RC_ENTRY_ID,
        slot=_SLOT,
        owner_identity_key=_OWNER_IDENTITY,
        required_properties=(
            f"switch.code_slots:{_SLOT}.enabled",
            f"text.code_slots:{_SLOT}.pin",
            f"text.code_slots:{_SLOT}.name",
        ),
    )
    assert intent is not None
    allocator = get_allocator(hass)
    assert allocator is not None
    live_code = allocator._registry.code_for_identity(_OWNER_IDENTITY)
    record = allocator._registry.record_for_identity(_OWNER_IDENTITY)
    assert live_code is not None and record is not None
    owner = next(item for item in record.owners if item.identity_key == _OWNER_IDENTITY)
    lockname = owner.lockname
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None and lockname is not None
    edits = [
        str((int(live_code) + step) % 10 ** len(live_code)).zfill(len(live_code))
        for step in (1, 2)
    ]

    identity = _OWNER_IDENTITY

    async def cycle(code: str) -> None:
        """Run one refresh cycle that observes ``code`` on the fenced slot."""
        await allocator.async_resolve_cycle(
            CycleRequest(
                observation=CycleObservation(
                    entry_id=_RC_ENTRY_ID,
                    lockname=lockname,
                    managed_slots=frozenset({_SLOT}),
                    observed_codes={code: _SLOT},
                    unreadable_slots=frozenset(),
                    keymaster_entry_id=_KM_ENTRY_ID,
                    keymaster_generation=lifecycle.generation,
                ),
                adoptions=[
                    AdoptionRequest(
                        entry_id=_RC_ENTRY_ID,
                        identity_key=identity,
                        code=code,
                        code_length=len(code),
                        lockname=lockname,
                        slot=_SLOT,
                        fingerprint_history=frozenset({_OWNER_IDENTITY}) - {identity},
                    )
                ],
                rekeys=[],
                allocations=[],
                active_keys={identity},
            )
        )

    await cycle(edits[0])
    await cycle(edits[1])
    assert {edits[0], edits[1]} <= allocator._registry.records.keys()
    if renamed:
        identity = "renamed-reservation"
        await cycle(edits[1])
        assert allocator._registry.code_for_identity(identity) == edits[1]
    for _ in range(3):
        await cycle(edits[1])
    assert edits[0] not in allocator._registry.records
    for _ in range(3):
        await cycle(live_code)

    # A renamed booking adopted the then-current edit as its own code, so
    # the restored code is now the hand-edited one.
    owned = edits[1] if renamed else live_code
    assert set(allocator._registry.records) == {live_code, owned}
    assert allocator._registry.code_for_identity(identity) == owned
    assert store.authorization_state is ProtectionAuthorizationState.READY
    assert "Withheld a registry update" not in caplog.text
