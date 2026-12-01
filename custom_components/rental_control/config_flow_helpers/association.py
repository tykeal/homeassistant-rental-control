# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Apply the Keymaster lock choice from the Options and Repair flows."""

from __future__ import annotations

from typing import Any

from homeassistant.components.persistent_notification import async_create
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.entry_info import lock_label
from ..allocator.lock_link_transition import LockLinkKind
from ..allocator.lock_link_transition import LockLinkTarget
from ..allocator.lock_link_transition import async_commit_lock_link_transition
from ..allocator.lock_link_transition import lock_link_kind
from ..allocator.models import ProtectionLoadResult
from ..allocator.singleton import get_allocator
from ..const import ASSOCIATION_CHOICE_DECIDE_LATER
from ..const import ASSOCIATION_CHOICE_LOCKLESS
from ..const import CONF_ASSOCIATION_ENTRY_CHOICE
from ..const import CONF_PENDING_KEYMASTER_ENTRY_ID
from ..const import LOCK_MANAGER
from ..const import NAME
from ..coordinator_helpers.config_update import AssociationApplyState
from ..coordinator_helpers.config_update import project_lock_link
from ..coordinator_helpers.config_update import replay_pending_association_transactions
from ..coordinator_helpers.lock_link import pending_transactions
from ..coordinator_helpers.lock_link import ready_protected_store
from ..helpers import configured_lock_entry
from .association_flow_models import AssociationFlowResult

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.

PREVIOUS_LOCK_NOTIFICATION_PREFIX = "rental_control_previous_lock_"


async def apply_lock_choice(
    flow: Any, user_input: dict[str, Any]
) -> AssociationFlowResult:
    """Commit the submitted lock choice before the flow saves anything else.

    An unchanged choice or ``decide_later`` keeps the link and lets the
    rest of the form save. A change is committed to the protected registry
    first and then written into the entry's data, so a failed commit saves
    nothing.
    """
    submitted = dict(user_input)
    if CONF_ASSOCIATION_ENTRY_CHOICE not in submitted:
        return AssociationFlowResult(submitted, {})
    choice = submitted.pop(CONF_ASSOCIATION_ENTRY_CHOICE)
    if not isinstance(choice, str):
        return _error(user_input, "invalid_association")
    entry: ConfigEntry = flow.config_entry
    old = AssociationTuple.from_config(entry.data)
    if old is None:
        return _error(user_input, "association_invalid_history")
    if _is_unchanged(entry, old, choice):
        return _unchanged_result(flow.hass, entry, user_input, submitted)
    target = _target(flow.hass, choice)
    if isinstance(target, str):
        error_field = "base" if target == "keymaster_entry_disabled" else None
        return _error(user_input, target, field=error_field)
    return await _commit_change(flow.hass, entry, old, target, user_input, submitted)


def _is_unchanged(entry: ConfigEntry, old: AssociationTuple, choice: str) -> bool:
    """Return whether a choice keeps the entry's current lock link.

    The current lock stays saveable even if it was removed or disabled
    since, so unrelated options never depend on its state (FR-006a).
    """
    if choice == ASSOCIATION_CHOICE_DECIDE_LATER:
        return True
    if choice == ASSOCIATION_CHOICE_LOCKLESS:
        return old.mode is AssociationMode.EXPLICIT_LOCKLESS or (
            old.mode is AssociationMode.LEGACY_UNRESOLVED
            and configured_lock_entry(old.legacy_lock_selection_raw) is None
            and CONF_PENDING_KEYMASTER_ENTRY_ID not in entry.data
        )
    if old.mode is AssociationMode.VERIFIED:
        return choice == old.verified_keymaster_entry_id
    return (
        old.mode is AssociationMode.LEGACY_UNRESOLVED
        and old.association_generation == 0
        and entry.data.get(CONF_PENDING_KEYMASTER_ENTRY_ID) == choice
    )


def _target(hass: HomeAssistant, choice: str) -> LockLinkTarget | str:
    """Resolve a new choice to a target, or return its error code."""
    if choice == ASSOCIATION_CHOICE_LOCKLESS:
        return LockLinkTarget(AssociationMode.EXPLICIT_LOCKLESS, None, None)
    candidate = hass.config_entries.async_get_entry(choice)
    if candidate is None or candidate.domain != LOCK_MANAGER:
        return "invalid_association"
    if candidate.disabled_by is not None:
        return "keymaster_entry_disabled"
    lockname = candidate.data.get("lockname")
    if not isinstance(lockname, str) or not lockname.strip():
        return "invalid_association"
    return LockLinkTarget(AssociationMode.VERIFIED, choice, lockname)


def _unchanged_result(
    hass: HomeAssistant,
    entry: ConfigEntry,
    user_input: dict[str, Any],
    submitted: dict[str, Any],
) -> AssociationFlowResult:
    """Save the other fields after replaying any committed link."""
    protected = ready_protected_store(hass)
    if protected is None:
        return AssociationFlowResult(submitted, {})
    if not _replay_settled(hass, entry, protected[1]):
        return _error(user_input, "association_replay_required")
    return AssociationFlowResult(submitted, {})


def _replay_settled(
    hass: HomeAssistant, entry: ConfigEntry, loaded: ProtectionLoadResult
) -> bool:
    """Return whether this entry's recorded link chain is already projected."""
    transactions = pending_transactions(loaded)
    if transactions is None:
        return False
    if not transactions:
        return True
    state = replay_pending_association_transactions(
        hass, transactions, entry_ids=frozenset({entry.entry_id})
    )
    return state is AssociationApplyState.CONFIG_ALREADY_CURRENT


async def _commit_change(
    hass: HomeAssistant,
    entry: ConfigEntry,
    old: AssociationTuple,
    target: LockLinkTarget,
    user_input: dict[str, Any],
    submitted: dict[str, Any],
) -> AssociationFlowResult:
    """Commit a confirm, added lock or switch, then project it."""
    allocator = get_allocator(hass)
    protected = ready_protected_store(hass)
    if allocator is None or protected is None:
        return _error(user_input, "association_unavailable", field="base")
    if not _replay_settled(hass, entry, protected[1]):
        return _error(user_input, "association_replay_required")
    kind = lock_link_kind(old, target)
    async with allocator._mutation_lock:
        outcome = await async_commit_lock_link_transition(
            allocator, entry.entry_id, old, target, kind
        )
        if not outcome.committed or outcome.transaction is None:
            return _error(user_input, "association_unavailable", field="base")
        state = project_lock_link(
            hass, entry.entry_id, old, outcome.transaction.changes[0].new
        )
    if state is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        return _error(user_input, "association_replay_required")
    if kind is LockLinkKind.SWITCH and outcome.had_lock_tracking:
        _notify_previous_lock(hass, entry, old, target)
    return AssociationFlowResult(submitted, {})


def _notify_previous_lock(
    hass: HomeAssistant,
    entry: ConfigEntry,
    old: AssociationTuple,
    target: LockLinkTarget,
) -> None:
    """Tell the user the codes on the previous lock were left in place."""
    new_lock = (
        "no lock"
        if target.keymaster_entry_id is None
        else lock_label(hass, target.keymaster_entry_id)
    )
    previous_lock = old.legacy_lock_selection_raw or "the previous lock"
    if old.verified_keymaster_entry_id is not None:
        previous = hass.config_entries.async_get_entry(old.verified_keymaster_entry_id)
        if previous is not None and previous.domain == LOCK_MANAGER and previous.title:
            previous_lock = previous.title
    async_create(
        hass,
        f"Rental Control entry **{entry.title}** now manages {new_lock}. "
        f"Door codes it placed on {previous_lock} were not removed; remove "
        "them in Keymaster if that lock is still in use.",
        title=f"{NAME} lock changed",
        notification_id=f"{PREVIOUS_LOCK_NOTIFICATION_PREFIX}{entry.entry_id}",
    )


def _error(
    user_input: dict[str, Any], error: str, *, field: str | None = None
) -> AssociationFlowResult:
    """Return one error while keeping the submitted form values."""
    return AssociationFlowResult(
        user_input, {field or CONF_ASSOCIATION_ENTRY_CHOICE: error}
    )
