# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Determine whether an entry may run Keymaster-facing behavior."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .allocator.associations import AssociationMode
from .allocator.associations import AssociationTuple
from .allocator.registry_storage_models import ProtectionAuthorizationState
from .const import ALLOCATOR
from .const import CONF_ASSOCIATION_GENERATION
from .const import CONF_ASSOCIATION_MODE
from .const import CONF_ASSOCIATION_TRANSACTION_ID
from .const import CONF_LOCK_ENTRY
from .const import CONF_PENDING_KEYMASTER_ENTRY_ID
from .const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from .const import DOMAIN
from .const import LOCK_MANAGER
from .const import PROTECTED_REGISTRY_STORE
from .helpers import configured_lock_entry
from .helpers import configured_lock_slug

_ASSOCIATION_FIELDS = frozenset(
    {
        CONF_ASSOCIATION_GENERATION,
        CONF_ASSOCIATION_MODE,
        CONF_ASSOCIATION_TRANSACTION_ID,
        CONF_VERIFIED_KEYMASTER_ENTRY_ID,
    }
)


def keymaster_runtime_enabled(
    config: Mapping[str, Any],
    *,
    legacy_runtime_lockname: str | None = None,
) -> bool:
    """Return whether persisted association state authorizes Keymaster behavior.

    Explicit locklessness and malformed or incomplete committed associations
    are calendar-only, even when a historical lock selector remains stored.
    """
    association = AssociationTuple.from_config(config)
    if association is None:
        return False

    if association.mode is AssociationMode.LEGACY_UNRESOLVED:
        # update_config may be projecting a just-submitted selector before HA
        # replaces ConfigEntry.data; only this pre-commit mode may use the
        # coordinator's already-normalized runtime selector.
        return (
            configured_lock_slug(config.get(CONF_LOCK_ENTRY)) is not None
            or legacy_runtime_lockname is not None
        )
    # A linked entry needs only its Keymaster entry ID; the lock name is
    # read from that entry, so a missing stored copy never disables it.
    return (
        association.mode is AssociationMode.VERIFIED
        and association.verified_keymaster_entry_id is not None
    )


def derived_lock_name(hass: Any, config: Mapping[str, Any]) -> str | None:
    """Return the runtime lock name, read from the linked Keymaster entry.

    A verified link takes the name from its Keymaster entry, so a stale,
    blank or missing copy in this entry's data is never used while that
    entry exists. A blank or missing Keymaster name yields ``None``. Only
    a removed Keymaster entry, an unresolved legacy selection or damaged
    data fall back to the stored copy; lockless entries have no name.
    """
    if explicitly_lockless(config):
        return None
    copy = configured_lock_entry(config.get(CONF_LOCK_ENTRY))
    association = AssociationTuple.from_config(config)
    if association is None or association.mode is not AssociationMode.VERIFIED:
        return copy
    keymaster_entry = _keymaster_entry(hass, association.verified_keymaster_entry_id)
    if keymaster_entry is None:
        return copy
    data = getattr(keymaster_entry, "data", None)
    return (
        configured_lock_entry(data.get("lockname"))
        if isinstance(data, Mapping)
        else None
    )


def lock_tracking_key(config: Mapping[str, Any]) -> str | None:
    """Return the key the allocator tracks this entry's lock records under.

    A linked entry's records are keyed by its Keymaster entry ID, so a
    Keymaster rename never moves them. An unlinked upgraded entry keeps
    its records parked under the slug of its stored lock name until it is
    linked; a lockless entry has no lock records.
    """
    association = AssociationTuple.from_config(config)
    if association is not None:
        if association.mode is AssociationMode.EXPLICIT_LOCKLESS:
            return None
        if association.mode is AssociationMode.VERIFIED:
            return association.verified_keymaster_entry_id
    return configured_lock_slug(config.get(CONF_LOCK_ENTRY))


def coordinator_lock_key(coordinator: Any) -> str | None:
    """Return a coordinator's allocator lock key, tolerating small doubles."""
    key = getattr(coordinator, "lock_key", None)
    if isinstance(key, str):
        return key
    if "lock_key" in getattr(coordinator, "__dict__", {}) and key is None:
        return None
    lockname = getattr(coordinator, "lockname", None)
    return lockname if isinstance(lockname, str) else None


def _keymaster_entry(hass: Any, keymaster_entry_id: str | None) -> Any | None:
    """Return the existing Keymaster config entry for an ID, if any."""
    if keymaster_entry_id is None:
        return None
    entries = getattr(hass, "config_entries", None)
    getter = getattr(entries, "async_get_entry", None)
    if not callable(getter):
        return None
    entry = getter(keymaster_entry_id)
    if entry is None or getattr(entry, "domain", None) != LOCK_MANAGER:
        return None
    return entry


def keymaster_lock_name_ambiguous(hass: Any, lockname: str) -> bool:
    """Return whether a lock name belongs to more than one Keymaster entry.

    Every configured Keymaster entry counts, loaded or not, so unloading
    one consumer cannot turn an ambiguous name into a single match.
    """
    wanted = configured_lock_slug(lockname)
    entries = getattr(hass, "config_entries", None)
    lister = getattr(entries, "async_entries", None)
    if wanted is None or not callable(lister):
        return False
    owners = 0
    for entry in lister(LOCK_MANAGER):
        data = getattr(entry, "data", None)
        if (
            isinstance(data, Mapping)
            and configured_lock_slug(data.get("lockname")) == wanted
        ):
            owners += 1
    return owners > 1


def explicitly_lockless(config: Mapping[str, Any]) -> bool:
    """Return whether the committed tuple explicitly selects no Keymaster lock."""
    association = AssociationTuple.from_config(config)
    return (
        association is not None
        and association.mode is AssociationMode.EXPLICIT_LOCKLESS
    )


def _protected_registry_required(coordinator: Any) -> bool:
    """Return whether runtime requires the protected registry."""
    data = getattr(getattr(coordinator, "hass", None), "data", None)
    domain_data = data.get(DOMAIN) if isinstance(data, dict) else None
    if not isinstance(domain_data, dict):
        return False
    allocator = domain_data.get(ALLOCATOR)
    return PROTECTED_REGISTRY_STORE in domain_data or (
        getattr(allocator, "_protection_required", False) is True
    )


def protected_legacy_unresolved(coordinator: Any) -> bool:
    """Block unverified evidence when protected config is missing or unresolved."""
    config = getattr(getattr(coordinator, "config_entry", None), "data", None)
    if not _protected_registry_required(coordinator):
        return False
    if not isinstance(config, Mapping):
        return True
    association = AssociationTuple.from_config(config)
    if association is None:
        return True
    return association.mode is AssociationMode.LEGACY_UNRESOLVED and (
        configured_lock_slug(config.get(CONF_LOCK_ENTRY)) is not None
        or configured_lock_slug(getattr(coordinator, "lockname", None)) is not None
    )


def lockless_allocation_allowed(hass: Any, config_entry: Any) -> bool:
    """Allow lockless allocation only for a safe, acknowledged association."""
    config = config_entry.data
    association = AssociationTuple.from_config(config)
    if association is None:
        return False
    if not _ASSOCIATION_FIELDS.intersection(config):
        return configured_lock_slug(config.get(CONF_LOCK_ENTRY)) is None
    if association.mode is not AssociationMode.EXPLICIT_LOCKLESS:
        return False
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    if (
        getattr(store, "authorization_state", None)
        is not ProtectionAuthorizationState.READY
    ):
        # An unusable registry cannot confirm the choice, but an entry
        # without a lock has no slot to protect (#1005).
        return True
    reader = getattr(store, "association_for_entry", None)
    try:
        return callable(reader) and reader(config_entry.entry_id) == association
    except Exception:
        return False


def coordinator_code_publication_allowed(coordinator: Any) -> bool:
    """Withhold stale codes when committed runtime authorization is absent."""
    if protected_legacy_unresolved(coordinator):
        return False
    entry = getattr(coordinator, "config_entry", None)
    config = getattr(entry, "data", None)
    if not isinstance(config, Mapping):
        return True
    if CONF_PENDING_KEYMASTER_ENTRY_ID in config:
        return False
    association = AssociationTuple.from_config(config)
    if association is None or _lock_link_change_pending(
        coordinator, config, association
    ):
        return False
    if coordinator_keymaster_runtime_enabled(coordinator):
        if _selected_keymaster_entry_removed(coordinator.hass, association):
            return False
        if (
            _protected_registry_required(coordinator)
            and association.mode is AssociationMode.VERIFIED
        ):
            from .coordinator_helpers.cycle_requests import (
                verified_observation_identity,
            )

            entry_id = getattr(entry, "entry_id", None)
            if not isinstance(entry_id, str):
                return False
            try:
                return (
                    verified_observation_identity(coordinator.hass, entry_id)
                    is not None
                )
            except Exception:
                return False
        return True
    return lockless_allocation_allowed(coordinator.hass, entry)


def _lock_link_change_pending(
    coordinator: Any, config: Mapping[str, Any], association: AssociationTuple
) -> bool:
    """Return whether the coordinator's lock binding is not current.

    Codes are withheld while a heal is pending, while the lock link
    changed after setup (the reload rebuilds the coordinator), and while a
    verified entry's runtime name is blank or differs from the name its
    Keymaster entry now carries (a rename that has not reloaded yet).
    """
    if getattr(coordinator, "lock_link_heal_pending", False) is True:
        return True
    if lock_link_changed(getattr(coordinator, "lock_link_at_setup", None), association):
        return True
    if association.mode is not AssociationMode.VERIFIED:
        return False
    derived = derived_lock_name(getattr(coordinator, "hass", None), config)
    if derived is None:
        return True
    lockname = getattr(coordinator, "lockname", None)
    if lockname is not None and not isinstance(lockname, str):
        return False
    return lockname != configured_lock_slug(derived)


def lock_link_changed(at_setup: Any, association: AssociationTuple | None) -> bool:
    """Return whether a committed tuple links a different lock than at setup.

    Only the lock the tuple points at matters; a recommit of the same link
    (a new generation or transaction) keeps the coordinator's binding.
    Damaged data is not a link change; it already withholds codes.
    """
    if not isinstance(at_setup, AssociationTuple) or association is None:
        return False
    return _lock_link_identity(at_setup) != _lock_link_identity(association)


def _lock_link_identity(association: AssociationTuple) -> tuple[Any, ...]:
    """Return the parts of a tuple that decide which lock it links."""
    if association.mode is AssociationMode.VERIFIED:
        return ("keymaster", association.verified_keymaster_entry_id)
    slug = (
        None
        if association.mode is AssociationMode.EXPLICIT_LOCKLESS
        else configured_lock_slug(association.legacy_lock_selection_raw)
    )
    return ("lockless",) if slug is None else ("legacy", slug)


def _selected_keymaster_entry_removed(hass: Any, association: AssociationTuple) -> bool:
    """Return whether a verified selection names a config entry that is gone.

    Only removal withholds codes; an unloaded, retrying or reloading entry
    still exists and keeps publishing its cached codes.
    """
    if (
        association.mode is not AssociationMode.VERIFIED
        or association.verified_keymaster_entry_id is None
    ):
        return False
    return (
        hass.config_entries.async_get_entry(association.verified_keymaster_entry_id)
        is None
    )


def coordinator_keymaster_runtime_enabled(coordinator: Any) -> bool:
    """Resolve the runtime gate for production coordinators and small test doubles."""
    enabled = getattr(coordinator, "keymaster_runtime_enabled", None)
    if isinstance(enabled, bool):
        return enabled
    config_entry = getattr(coordinator, "config_entry", None)
    config = getattr(config_entry, "data", None)
    if isinstance(config, Mapping):
        return keymaster_runtime_enabled(
            config,
            legacy_runtime_lockname=getattr(coordinator, "lockname", None),
        )
    return configured_lock_slug(getattr(coordinator, "lockname", None)) is not None
