# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Bring an entry's lock link up to date before and while it runs.

The reconcile runs at setup, before the coordinator exists, and again on
coordinator refreshes while a lock-link change is still pending. It
replays a tuple the protected store already committed, completes a
deferred link and heals development-build lock records. A commit made
during a refresh rebinds the entry through a reload, because the
coordinator, its event overrides and its listeners were built for the
previous lock.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from ..allocator.association_transactions import AssociationTransaction
from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.lock_link_transition import LockLinkKind
from ..allocator.lock_link_transition import LockLinkTarget
from ..allocator.lock_link_transition import async_commit_lock_link_transition
from ..allocator.lock_link_transition import is_lock_switch
from ..allocator.models import ProtectionAuthorizationState
from ..allocator.models import ProtectionLoadResult
from ..allocator.models import ProtectionLoadState
from ..allocator.singleton import get_allocator
from ..const import ALLOCATOR
from ..const import CONF_PENDING_KEYMASTER_ENTRY_ID
from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from ..helpers import configured_lock_slug
from .config_update import AssociationApplyState
from .config_update import project_lock_link
from .config_update import replay_pending_association_transactions

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LockLinkReconcileResult:
    """Outcome of one lock-link reconcile.

    ``committed`` reports that the entry's lock link changed, and
    ``heal_pending`` that codes must stay withheld until a later reconcile
    heals the entry's lock records.
    """

    committed: bool = False
    heal_pending: bool = False


def ready_protected_store(
    hass: HomeAssistant,
) -> tuple[Any, ProtectionLoadResult] | None:
    """Return the protected store and its current READY v2 snapshot."""
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    loaded = getattr(store, "loaded_result", None)
    if (
        store is None
        or getattr(store, "authorization_state", None)
        is not ProtectionAuthorizationState.READY
        or loaded is None
        or loaded.state is not ProtectionLoadState.VALID_V2
        or not isinstance(loaded.transaction_id, str)
        or not isinstance(loaded.generation, int)
        or not isinstance(loaded.data, dict)
    ):
        return None
    return store, loaded


def pending_transactions(
    loaded: ProtectionLoadResult,
) -> tuple[AssociationTransaction, ...] | None:
    """Parse the snapshot's pending association chain, or None if damaged."""
    data = loaded.data if isinstance(loaded.data, dict) else None
    pending = data.get("pending_config") if data is not None else None
    if not isinstance(pending, list):
        return None
    transactions: list[AssociationTransaction] = []
    for record in pending:
        transaction = AssociationTransaction.from_record(record)
        if transaction is None:
            return None
        transactions.append(transaction)
    return tuple(transactions)


def lock_link_reconcile_needed(coordinator: Any) -> bool:
    """Return whether a refresh must reconcile before running a cycle."""
    entry = getattr(coordinator, "config_entry", None)
    data = getattr(entry, "data", None)
    return (
        isinstance(data, Mapping) and CONF_PENDING_KEYMASTER_ENTRY_ID in data
    ) or getattr(coordinator, "lock_link_heal_pending", False) is True


async def async_reconcile_lock_link(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Any | None = None,
) -> LockLinkReconcileResult:
    """Replay, link and heal the entry's lock link, in that order.

    ``coordinator`` is None at setup, where the coordinator is built from
    the projected data afterwards. On a refresh, a commit rebinds the
    entry through a reload and the pending heal flag is updated in place.
    """
    committed = _replay_committed_tuple(hass, entry)
    linked = await _async_complete_pending_link(hass, entry)
    heal_committed, heal_pending = await _async_heal_lock_records(hass, entry)
    result = LockLinkReconcileResult(
        committed=committed or linked or heal_committed, heal_pending=heal_pending
    )
    if coordinator is not None:
        coordinator.lock_link_heal_pending = result.heal_pending
        if result.committed:
            _schedule_rebind(hass, entry, coordinator)
    return result


def _replay_committed_tuple(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Project the store's tuple into config when the pending chain proves it.

    Only this entry's changes are projected, so entries deleted since a
    transaction was recorded cannot block the replay (research R8a).
    """
    protected = ready_protected_store(hass)
    if protected is None:
        return False
    store, loaded = protected
    reader = getattr(store, "association_for_entry", None)
    stored = reader(entry.entry_id) if callable(reader) else None
    if stored is None or stored == AssociationTuple.from_config(entry.data):
        return False
    transactions = pending_transactions(loaded)
    if not transactions:
        return False
    state = replay_pending_association_transactions(
        hass, transactions, entry_ids=frozenset({entry.entry_id})
    )
    if state is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        _LOGGER.warning(
            "Rental Control entry %s could not replay its committed lock "
            "link (%s); door codes stay withheld until it is resolved",
            entry.entry_id,
            state.value,
        )
        return False
    return True


async def _async_complete_pending_link(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Link a newly created entry to the Keymaster entry chosen at create time.

    The registry cannot record a link for an entry that does not exist yet,
    so the create flow leaves the choice as a pending key. The link commits
    even if that Keymaster entry was removed or disabled since; the entry
    then behaves like any entry whose lock is gone (FR-017). A key left on
    an entry whose link already moved on is dropped (FR-009).
    """
    pending = entry.data.get(CONF_PENDING_KEYMASTER_ENTRY_ID)
    if pending is None:
        return False
    association = AssociationTuple.from_config(entry.data)
    if (
        not isinstance(pending, str)
        or not pending
        or association is None
        or association.mode is not AssociationMode.LEGACY_UNRESOLVED
        or association.association_generation != 0
    ):
        data = dict(entry.data)
        data.pop(CONF_PENDING_KEYMASTER_ENTRY_ID, None)
        hass.config_entries.async_update_entry(entry, data=data)
        return False
    allocator = get_allocator(hass)
    if ready_protected_store(hass) is None or allocator is None:
        return False
    target = LockLinkTarget(
        AssociationMode.VERIFIED, pending, association.legacy_lock_selection_raw
    )
    async with allocator._mutation_lock:
        outcome = await async_commit_lock_link_transition(
            allocator, entry.entry_id, association, target, LockLinkKind.LINK
        )
        if not outcome.committed or outcome.transaction is None:
            _LOGGER.warning(
                "Rental Control entry %s could not link its chosen Keymaster "
                "lock yet; door codes stay withheld until it succeeds",
                entry.entry_id,
            )
            return False
        state = project_lock_link(
            hass, entry.entry_id, association, outcome.transaction.changes[0].new
        )
    if state is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        _LOGGER.warning(
            "Rental Control entry %s linked its Keymaster lock but could not "
            "update its settings (%s); the next load replays it",
            entry.entry_id,
            state.value,
        )
    return True


def _protection_required(hass: HomeAssistant) -> bool:
    """Return whether this installation keeps a protected registry."""
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return False
    allocator = domain_data.get(ALLOCATOR)
    return PROTECTED_REGISTRY_STORE in domain_data or (
        getattr(allocator, "_protection_required", False) is True
    )


def _has_misplaced_lock_owner(allocator: Any, rc_entry_id: str, key: str) -> bool:
    """Return whether the entry owns a lock-bound record not keyed by ``key``."""
    registry = getattr(allocator, "_registry", None)
    records = getattr(registry, "records", None)
    if not isinstance(records, Mapping):
        return False
    return any(
        owner.entry_id == rc_entry_id
        and owner.lockname is not None
        and owner.lockname != key
        for record in records.values()
        for owner in record.owners
    )


async def _async_heal_lock_records(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[bool, bool]:
    """Release a linked entry's records that are not keyed by its lock.

    Development builds keyed linked entries' records by lock name. Those
    records are released without contacting the lock, and adoption reads
    the slots again under the Keymaster entry ID (FR-015a). Returns
    whether a heal committed and whether one is still pending.
    """
    association = AssociationTuple.from_config(entry.data)
    if (
        association is None
        or association.mode is not AssociationMode.VERIFIED
        or association.verified_keymaster_entry_id is None
    ):
        return False, False
    key = association.verified_keymaster_entry_id
    allocator = get_allocator(hass)
    if ready_protected_store(hass) is None or allocator is None:
        return False, _protection_required(hass)
    async with allocator._mutation_lock:
        if not _has_misplaced_lock_owner(allocator, entry.entry_id, key):
            return False, False
        target = LockLinkTarget(
            AssociationMode.VERIFIED, key, association.legacy_lock_selection_raw
        )
        outcome = await async_commit_lock_link_transition(
            allocator, entry.entry_id, association, target, LockLinkKind.HEAL
        )
        if not outcome.committed or outcome.transaction is None:
            _LOGGER.warning(
                "Rental Control entry %s could not release lock records "
                "kept under an old key; door codes stay withheld until "
                "it succeeds",
                entry.entry_id,
            )
            return False, True
        state = project_lock_link(
            hass,
            entry.entry_id,
            association,
            outcome.transaction.changes[0].new,
        )
    if state is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        _LOGGER.warning(
            "Rental Control entry %s healed its lock records but could not "
            "update its settings (%s); the next load replays it",
            entry.entry_id,
            state.value,
        )
    return True, False


def _schedule_rebind(hass: HomeAssistant, entry: ConfigEntry, coordinator: Any) -> None:
    """Rebuild the entry for its new lock link after a refresh-time commit.

    The update listener is registered only after the first refresh, so a
    commit made during setup asks setup to reload once it is registered.
    """
    if entry.state is ConfigEntryState.LOADED:
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    coordinator.lock_link_reload_pending = True


async def async_rebind_slot_cache(
    coordinator: Any, store: Any, config: Mapping[str, Any]
) -> None:
    """Keep the slot cache for a same-lock confirm; drop it otherwise.

    A same-lock cache that cannot be saved under its new key is left as it
    is: the reload migrates the legacy-keyed cache from the committed
    confirm, so its pending clears and grace counts are never lost.
    """
    confirmed = _confirmed_lock_key(coordinator, config)
    if confirmed is not None:
        try:
            await coordinator.async_rekey_slot_store(store, confirmed)
        except Exception:
            _LOGGER.warning(
                "Failed to save the Rental Control slot cache for its "
                "confirmed lock; the reload keeps it"
            )
        return
    try:
        await store.async_remove()
    except Exception:
        _LOGGER.warning("Failed to remove the Rental Control slot cache")


def _confirmed_lock_key(coordinator: Any, config: Mapping[str, Any]) -> str | None:
    """Return the Keymaster entry ID a same-lock confirm links, if it is one."""
    at_setup = getattr(coordinator, "lock_link_at_setup", None)
    association = AssociationTuple.from_config(config)
    if (
        not isinstance(at_setup, AssociationTuple)
        or at_setup.mode is not AssociationMode.LEGACY_UNRESOLVED
        or association is None
        or association.mode is not AssociationMode.VERIFIED
        or is_lock_switch(at_setup, association)
    ):
        return None
    return association.verified_keymaster_entry_id


def slot_cache_confirmed(
    hass: HomeAssistant, rc_entry_id: str, cache_key: str | None, lock_key: str
) -> bool:
    """Return whether committed evidence proves a cache is for the same lock.

    A same-lock confirm committed while the entry was unloaded never ran
    the loaded rebind, so its cache still carries the legacy lock slug.
    The cache is kept only when the entry's latest committed change is
    that confirm: from the legacy lock named by the cache to the verified
    lock it now runs on, without a switch.
    """
    ready = ready_protected_store(hass)
    chain = pending_transactions(ready[1]) if ready is not None else None
    if ready is None or chain is None or cache_key is None:
        return False
    current = ready[0].association_for_entry(rc_entry_id)
    if (
        current is None
        or current.mode is not AssociationMode.VERIFIED
        or current.verified_keymaster_entry_id != lock_key
    ):
        return False
    for transaction in reversed(chain):
        for change in transaction.changes:
            if change.rc_entry_id == rc_entry_id:
                return (
                    change.new == current
                    and change.old.mode is AssociationMode.LEGACY_UNRESOLVED
                    and not is_lock_switch(change.old, change.new)
                    and configured_lock_slug(change.old.legacy_lock_selection_raw)
                    == cache_key
                )
    return False


__all__ = [
    "LockLinkReconcileResult",
    "async_rebind_slot_cache",
    "async_reconcile_lock_link",
    "lock_link_reconcile_needed",
    "pending_transactions",
    "ready_protected_store",
    "slot_cache_confirmed",
]
