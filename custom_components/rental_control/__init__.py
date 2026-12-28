# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2021 Andrew Grimberg <tykeal@bardicgrove.org>
##############################################################################
# COPYRIGHT 2021 Andrew Grimberg
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Apache 2.0 License
# which accompanies this distribution, and is available at
# https://www.apache.org/licenses/LICENSE-2.0
#
# Contributors:
#   Andrew Grimberg - Initial implementation
##############################################################################
"""The Rental Control integration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.components.persistent_notification import async_create
from homeassistant.components.persistent_notification import async_dismiss
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant

from .allocator import async_get_or_create_allocator
from .allocator import code_origin
from .allocator import get_allocator
from .allocator import recovery
from .allocator.associations import AssociationTuple
from .allocator.barrier_repairs import dismiss_barrier_repairs
from .allocator.barrier_repairs import sync_barrier_repairs
from .allocator.barrier_repairs import unload_barrier_repairs
from .const import CONF_CREATION_DATETIME
from .const import CONF_GENERATE
from .const import COORDINATOR
from .const import DOMAIN
from .const import NAME
from .const import PLATFORMS
from .const import UNSUB_LISTENERS
from .coordinator import RentalControlCoordinator
from .coordinator_helpers import allocation_failure
from .coordinator_helpers import door_code_alerts
from .coordinator_helpers import generator_divergence
from .coordinator_helpers import withheld_cycles
from .coordinator_helpers.adoption_gate import forget_entry as forget_gate_report
from .coordinator_helpers.config_update import preserve_committed_association_tuple
from .coordinator_helpers.keymaster_version_issue import (
    register_keymaster_version_tracking,
)
from .coordinator_helpers.keymaster_version_issue import (
    unregister_keymaster_version_tracking,
)
from .coordinator_helpers.lock_link import async_rebind_slot_cache
from .coordinator_helpers.lock_link import async_reconcile_lock_link
from .coordinator_helpers.slot_exclusions import dismiss_excluded_slots
from .coordinator_helpers.unreadable_slots import dismiss_unreadable_slots
from .guest_names import GuestNames
from .guest_names import guest_name_store
from .keymaster_feedback_listener import async_start_listener as async_start_listener
from .keymaster_feedback_listener import (
    lifecycle_listener_callback as _lifecycle_listener_callback,
)
from .keymaster_lifecycle import start_keymaster_lifecycle
from .keymaster_lifecycle import stop_keymaster_lifecycle
from .keymaster_runtime import coordinator_keymaster_runtime_enabled
from .keymaster_runtime import lock_link_changed
from .keymaster_runtime import lock_tracking_key
from .listeners import (
    async_register_keymaster_listener as async_register_keymaster_listener,
)
from .migrations import async_migrate_entry as async_migrate_entry
from .startup_readability import (
    _needs_startup_readability_refresh as _needs_startup_readability_refresh,
)
from .startup_readability import (
    async_arm_startup_readability_refresh as async_arm_startup_readability_refresh,
)
from .startup_readability import reset_startup_readability_watcher
from .util import async_reload_package_platforms
from .util import delete_rc_and_base_folder
from .util import get_entry_data

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up Rental Control from a config entry."""
    _LOGGER.debug(
        "Running init async_setup_entry for calendar %s",
        config_entry.data.get(CONF_NAME),
    )
    should_generate_package = _consume_generate_flag(hass, config_entry)

    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {}

    allocator = await async_get_or_create_allocator(hass)
    registered_allocator_entry = False
    remove_update_listener = None
    try:
        reconcile = await async_reconcile_lock_link(hass, config_entry)
        if _entry_has_lock(config_entry):
            await allocator.async_register_entry(config_entry.entry_id)
            registered_allocator_entry = True

        coordinator = await _async_prepare_coordinator(hass, config_entry)
        coordinator.lock_link_heal_pending = reconcile.heal_pending
        await _async_start_coordinator(hass, config_entry, coordinator)
        register_keymaster_version_tracking(hass, config_entry.entry_id)
        # An unload dropped the entry's grace timer; re-arm it if the first
        # refresh left the barrier in place.
        sync_barrier_repairs(allocator)

        remove_update_listener = config_entry.add_update_listener(update_listener)
        if getattr(coordinator, "lock_link_reload_pending", False) is True:
            # A reconcile during the first refresh changed the lock link
            # before this listener existed; rebuild for the new lock.
            hass.config_entries.async_schedule_reload(config_entry.entry_id)

        # remove files if needed
        if should_generate_package:
            delete_rc_and_base_folder(hass, config_entry)

        return True
    except asyncio.CancelledError, Exception:
        await _async_cleanup_entry_setup_failure(hass, config_entry)
        if remove_update_listener is not None:
            remove_update_listener()
        if registered_allocator_entry:
            await allocator.async_unregister_entry(config_entry.entry_id)
        raise


def _consume_generate_flag(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Drop the one-shot package-generation flag, returning whether it was set."""
    config = config_entry.data
    should_generate_package = config.get(CONF_GENERATE)
    updated_config = config.copy()
    updated_config.pop(CONF_GENERATE, None)
    if updated_config != config_entry.data:
        hass.config_entries.async_update_entry(config_entry, data=updated_config)
    return bool(should_generate_package)


async def _async_prepare_coordinator(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> RentalControlCoordinator:
    """Build a coordinator with its slot store and Keymaster state loaded."""
    coordinator = RentalControlCoordinator(
        hass=hass,
        config_entry=config_entry,
    )

    # Load Store before Keymaster bootstrap (ordering fix for #597)
    await coordinator.async_load_slot_store()
    coordinator.guest_names = GuestNames(hass, config_entry.entry_id)

    # Inject cache-only mappings. Physical Keymaster state is re-read during
    # every coordinator refresh, so missing cache never triggers adoption.
    persisted = coordinator.get_persisted_slot_mappings()
    if persisted and coordinator.event_overrides is not None:
        coordinator.event_overrides.load_persisted_mappings(persisted)

    # Bootstrap Keymaster slot overrides from current HA state before
    # first refresh so overrides are checked against the initial data
    await coordinator.async_setup_keymaster_overrides()
    return coordinator


async def _async_start_coordinator(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    coordinator: RentalControlCoordinator,
) -> None:
    """Publish the coordinator, run its first refresh and set up platforms."""
    startup_slots_unreadable, _ = _needs_startup_readability_refresh(hass, coordinator)

    hass.data[DOMAIN][config_entry.entry_id] = {
        COORDINATOR: coordinator,
        UNSUB_LISTENERS: [],
    }
    coordinator._checkin_restore_pending = True

    start_keymaster_lifecycle(
        hass,
        config_entry,
        coordinator,
        on_resolved=_lifecycle_listener_callback(hass, config_entry, coordinator),
    )

    # Perform first data refresh before platform setup to guarantee
    # coordinator.data is populated when entities are created
    await coordinator.async_config_entry_first_refresh()

    async_arm_startup_readability_refresh(
        hass,
        config_entry,
        coordinator,
        startup_slots_unreadable=startup_slots_unreadable,
    )

    # Start listeners if needed
    await async_start_listener(hass, config_entry)

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    coordinator._checkin_restore_pending = False

    # Register keymaster event bus listener after platform setup
    # so the checkin sensor reference is available (T024/T026)
    if coordinator_keymaster_runtime_enabled(coordinator) and coordinator.lockname:
        async_register_keymaster_listener(hass, config_entry)


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Handle removal of an entry."""
    config = config_entry.data
    rc_name = config.get(CONF_NAME)
    _LOGGER.debug("Running async_unload_entry for rental_control %s", rc_name)

    notification_id = f"{DOMAIN}_{rc_name}_unload"
    async_create(
        hass,
        (
            f"Removing `{rc_name}` and all of the files that were generated for "
            "it. This may take some time so don't panic. This message will "
            "automatically clear when removal is complete."
        ),
        title=f"{NAME} - Removing `{rc_name}`",
        notification_id=notification_id,
    )

    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )

    if unload_ok:
        unregister_keymaster_version_tracking(hass, config_entry.entry_id)

        # Remove all package files and the base folder if needed
        await hass.async_add_executor_job(delete_rc_and_base_folder, hass, config_entry)

        await async_reload_package_platforms(hass)

        stop_keymaster_lifecycle(hass, config_entry.entry_id)

        # Unsubscribe from any listeners
        for unsub_listener in list(
            hass.data[DOMAIN][config_entry.entry_id].get(UNSUB_LISTENERS, [])
        ):
            unsub_listener()
        hass.data[DOMAIN][config_entry.entry_id].get(UNSUB_LISTENERS, []).clear()

        allocator = get_allocator(hass)
        if (
            allocator is not None
            and config_entry.entry_id in allocator.diagnostics["pending_adoption"]
        ):
            await allocator.async_unregister_entry(config_entry.entry_id)
        if allocator is not None:
            unload_barrier_repairs(allocator, config_entry.entry_id)

        dismiss_unreadable_slots(hass, config_entry.entry_id)
        dismiss_excluded_slots(hass, config_entry.entry_id)
        forget_gate_report(config_entry.entry_id)
        allocation_failure.forget_entry(hass, config_entry.entry_id)
        door_code_alerts.forget_entry(hass, config_entry.entry_id)
        withheld_cycles.forget_entry(hass, allocator, config_entry.entry_id)
        generator_divergence.forget_entry(config_entry.entry_id)
        code_origin.forget_entry(config_entry.entry_id)

        hass.data[DOMAIN].pop(config_entry.entry_id)

    async_dismiss(hass, notification_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Handle permanent removal of a Rental Control entry."""
    from .sensors.checkin.checkout_expiry_retry import dismiss_early_expiry_notice

    await guest_name_store(hass, config_entry.entry_id).async_remove()
    dismiss_early_expiry_notice(hass, config_entry.entry_id)
    unregister_keymaster_version_tracking(hass, config_entry.entry_id)
    dismiss_unreadable_slots(hass, config_entry.entry_id)
    dismiss_excluded_slots(hass, config_entry.entry_id)
    forget_gate_report(config_entry.entry_id)
    allocation_failure.forget_entry(hass, config_entry.entry_id)
    door_code_alerts.forget_entry(hass, config_entry.entry_id)
    generator_divergence.forget_entry(config_entry.entry_id)
    code_origin.forget_entry(config_entry.entry_id)
    dismiss_barrier_repairs(hass, config_entry.entry_id)
    allocator = get_allocator(hass)
    withheld_cycles.forget_entry(hass, allocator, config_entry.entry_id)
    if allocator is None:
        return
    report = await allocator.async_mark_entry_removed(config_entry.entry_id)
    if report.retained:
        _LOGGER.warning(
            "Retained orphaned shared code allocations for removed entry %s: %s",
            config_entry.entry_id,
            [
                {"code_ref": outcome.code_ref, "reason": outcome.reason}
                for outcome in report.retained
            ],
        )


async def _async_cleanup_entry_setup_failure(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Release listeners and partially loaded platforms after setup failure."""
    unregister_keymaster_version_tracking(hass, config_entry.entry_id)
    entry_data = hass.data[DOMAIN].get(config_entry.entry_id)
    if entry_data is None:
        return

    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )
    if not unload_ok:
        _LOGGER.warning(
            "Keeping entry data for %s after setup failure because platform "
            "teardown did not complete",
            config_entry.entry_id,
        )
        return

    for unsub_listener in list(entry_data.get(UNSUB_LISTENERS, [])):
        unsub_listener()
    entry_data.get(UNSUB_LISTENERS, []).clear()
    stop_keymaster_lifecycle(hass, config_entry.entry_id)

    hass.data[DOMAIN].pop(config_entry.entry_id, None)


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Update listener."""
    entry_data = get_entry_data(hass, config_entry.entry_id)
    # No need to update if the options match the data
    if not config_entry.options:
        coordinator = entry_data.get(COORDINATOR) if entry_data else None
        if (
            coordinator is not None
            and getattr(coordinator, "lock_link_options_pending", False) is not True
            and _lock_link_changed(coordinator, config_entry.data)
        ):
            await _async_rebind_lock_link(hass, config_entry, coordinator)
        return

    # Guard against listener firing after entry has been unloaded
    if entry_data is None:
        return

    new_data = preserve_committed_association_tuple(
        config_entry.data, config_entry.options
    )
    new_data.pop(CONF_GENERATE, None)

    coordinator = entry_data[COORDINATOR]
    coordinator.lock_link_options_pending = False

    # do not update the creation datetime if it already exists (which it should)
    new_data[CONF_CREATION_DATETIME] = coordinator.created

    hass.config_entries.async_update_entry(
        entry=config_entry,
        unique_id=config_entry.unique_id,
        data=new_data,
        title=new_data[CONF_NAME],
        options={},
    )
    if _lock_link_changed(coordinator, new_data):
        await _async_rebind_lock_link(hass, config_entry, coordinator)
        return
    allocator = get_allocator(hass)
    if allocator is not None and recovery.needs_readoption(
        allocator, config_entry.entry_id, new_data
    ):
        await allocator.async_register_entry(config_entry.entry_id)

    await coordinator.update_config(new_data)

    entry_data = get_entry_data(hass, config_entry.entry_id)
    if entry_data is None:
        return
    coordinator = entry_data[COORDINATOR]
    reset_startup_readability_watcher(hass, config_entry.entry_id)
    start_keymaster_lifecycle(
        hass,
        config_entry,
        coordinator,
        on_resolved=_lifecycle_listener_callback(hass, config_entry, coordinator),
    )

    # Unsubscribe to any listeners so we can create new ones
    for unsub_listener in list(entry_data.get(UNSUB_LISTENERS, [])):
        unsub_listener()
    entry_data.get(UNSUB_LISTENERS, []).clear()

    if coordinator_keymaster_runtime_enabled(coordinator) and coordinator.lockname:
        await async_start_listener(hass, config_entry)
        async_register_keymaster_listener(hass, config_entry)
    else:
        _LOGGER.debug("Skipping re-adding listeners")


def _lock_link_changed(coordinator: Any, config: Mapping[str, Any]) -> bool:
    """Return whether the lock link differs from the one set up with."""
    return lock_link_changed(
        getattr(coordinator, "lock_link_at_setup", None),
        AssociationTuple.from_config(config),
    )


async def _async_rebind_lock_link(
    hass: HomeAssistant, config_entry: ConfigEntry, coordinator: Any
) -> None:
    """Rebuild the entry for a changed lock link instead of updating in place.

    The coordinator, event overrides and listeners were built for the
    previous lock, so they are replaced by a reload. The slot cache only
    describes the previous lock and is dropped first. Confirming the lock
    a legacy entry already used is not a switch: its slots, pending
    clears and grace counts still hold, so the cache is kept and saved
    under the lock's Keymaster entry ID, which the reload loads it by.
    """
    if getattr(coordinator, "lock_link_rebind_scheduled", False) is True:
        return
    coordinator.lock_link_rebind_scheduled = True
    store = getattr(coordinator, "_store", None)
    coordinator._store = None
    if store is not None:
        await async_rebind_slot_cache(coordinator, store, config_entry.data)
    hass.config_entries.async_schedule_reload(config_entry.entry_id)


def _entry_has_lock(config_entry: ConfigEntry) -> bool:
    """Return whether a config entry should participate in code adoption."""
    return lock_tracking_key(config_entry.data) is not None
