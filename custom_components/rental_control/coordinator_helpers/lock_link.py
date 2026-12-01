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
from ..allocator.associations import AssociationTuple
from ..allocator.models import ProtectionAuthorizationState
from ..allocator.models import ProtectionLoadResult
from ..allocator.models import ProtectionLoadState
from ..const import CONF_PENDING_KEYMASTER_ENTRY_ID
from ..const import DOMAIN
from ..const import PROTECTED_REGISTRY_STORE
from .config_update import AssociationApplyState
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
    result = LockLinkReconcileResult(committed=committed)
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


def _schedule_rebind(hass: HomeAssistant, entry: ConfigEntry, coordinator: Any) -> None:
    """Rebuild the entry for its new lock link after a refresh-time commit.

    The update listener is registered only after the first refresh, so a
    commit made during setup asks setup to reload once it is registered.
    """
    if entry.state is ConfigEntryState.LOADED:
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    coordinator.lock_link_reload_pending = True


__all__ = [
    "LockLinkReconcileResult",
    "async_reconcile_lock_link",
    "lock_link_reconcile_needed",
    "pending_transactions",
    "ready_protected_store",
]
