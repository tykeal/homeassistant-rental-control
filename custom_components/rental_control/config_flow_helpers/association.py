# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed config-flow handling for verified Keymaster associations."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry

from ..allocator.association_references import has_known_original_safety_record
from ..allocator.association_references import original_keymaster_entry_for_references
from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.lock_link_transition import LockLinkTarget
from ..allocator.lock_link_transition import async_commit_lock_link_transition
from ..allocator.lock_link_transition import lock_link_kind
from ..allocator.models import ProtectionLoadResult
from ..allocator.singleton import get_allocator
from ..const import ASSOCIATION_CHOICE_LOCKLESS
from ..const import ASSOCIATION_CHOICE_NO_CHANGE
from ..const import CONF_ASSOCIATION_ATTEST_SAME_LOCK
from ..const import CONF_ASSOCIATION_ENTRY_CHOICE
from ..const import CONF_LOCK_ENTRY
from ..const import LOCK_ENTRY_NONE
from ..const import LOCK_MANAGER
from ..const import STORE_CODE_REGISTRY_KEY
from ..coordinator_helpers.config_update import AssociationApplyState
from ..coordinator_helpers.config_update import async_commit_association_transaction
from ..coordinator_helpers.config_update import project_lock_link
from ..coordinator_helpers.config_update import replay_pending_association_transactions
from ..coordinator_helpers.lock_link import pending_transactions
from ..coordinator_helpers.lock_link import ready_protected_store
from ..helpers import configured_lock_entry
from .association_flow_models import AssociationFlowResult
from .association_flow_models import AssociationIntent
from .association_transaction import build_association_transaction
from .schemas import lock_entry_convert


async def apply_association_selection(
    flow: Any, user_input: dict[str, Any]
) -> AssociationFlowResult:
    """Acknowledge association state before exposing its options projection."""
    allocator = get_allocator(flow.hass)
    if allocator is not None and allocator._protection_required:
        async with allocator._mutation_lock:
            return await _apply_association_selection(flow, user_input)
    return await _apply_association_selection(flow, user_input)


async def _apply_association_selection(
    flow: Any, user_input: dict[str, Any]
) -> AssociationFlowResult:
    """Run validation and durable association transition under its coordinator."""
    intent_or_result = _build_intent(flow, user_input)
    if isinstance(intent_or_result, AssociationFlowResult):
        return intent_or_result
    intent = intent_or_result
    if not intent.changes_tuple:
        return _unchanged_association_result(flow, intent)

    protected = _ready_protected_store(flow)
    if protected is None:
        if intent.old.mode is not AssociationMode.LEGACY_UNRESOLVED:
            return _association_error(
                user_input,
                "association_repair_required",
                field=CONF_LOCK_ENTRY,
            )
        return _association_error(user_input, "association_unavailable")
    protected_store, loaded = protected
    if not isinstance(loaded.data, dict):
        return _association_error(user_input, "association_unavailable")
    replay_state = _replay_pending_projection(flow, loaded)
    if replay_state not in {
        None,
        AssociationApplyState.CONFIG_ALREADY_CURRENT,
    }:
        return _association_error(user_input, "association_replay_required")

    if (
        intent.old.mode is AssociationMode.LEGACY_UNRESOLVED
        and intent.mode is AssociationMode.VERIFIED
    ):
        return await _apply_lock_link(flow, intent)

    reference_reader = getattr(
        protected_store, "association_references_for_entry", None
    )
    if not callable(reference_reader):
        return _association_error(user_input, "association_unavailable")
    affected_references = reference_reader(intent.rc_entry_id)
    if affected_references is None:
        return _association_error(user_input, "association_unavailable")
    original_entry, evidence_error = _independent_original_entry(
        intent,
        loaded.data,
        tuple(affected_references),
    )
    if evidence_error is not None:
        return evidence_error

    transaction = build_association_transaction(
        intent,
        loaded,
        tuple(affected_references),
        independently_proven_original=original_entry,
    )
    if isinstance(transaction, AssociationFlowResult):
        return transaction
    base_envelope = {
        "version": 2,
        "minor_version": 1,
        "key": STORE_CODE_REGISTRY_KEY,
        "data": loaded.data,
    }
    outcome = await async_commit_association_transaction(
        flow.hass,
        protected_store,
        base_envelope,
        transaction,
    )
    if outcome in {
        AssociationApplyState.CONFIG_CHANGED,
        AssociationApplyState.CONFIG_REPLAY_REQUIRED,
    }:
        return _association_error(user_input, "association_replay_required")
    if outcome is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        return _association_error(user_input, "association_unavailable")
    return AssociationFlowResult(intent.submitted, {})


async def _apply_lock_link(
    flow: Any, intent: AssociationIntent
) -> AssociationFlowResult:
    """Link an unresolved entry so its records are keyed by the Keymaster ID.

    The transition re-keys records parked under the legacy lock name, so
    no commit leaves a verified entry with name-keyed records (FR-008).
    """
    allocator = get_allocator(flow.hass)
    if allocator is None:
        return _association_error(intent.form_input, "association_unavailable")
    target = LockLinkTarget(
        AssociationMode.VERIFIED, intent.keymaster_entry_id, intent.legacy_raw
    )
    outcome = await async_commit_lock_link_transition(
        allocator,
        intent.rc_entry_id,
        intent.old,
        target,
        lock_link_kind(intent.old, target),
    )
    if not outcome.committed or outcome.transaction is None:
        return _association_error(intent.form_input, "association_unavailable")
    state = project_lock_link(
        flow.hass,
        intent.rc_entry_id,
        intent.old,
        outcome.transaction.changes[0].new,
    )
    if state is not AssociationApplyState.CONFIG_WRITE_SCHEDULED:
        return _association_error(intent.form_input, "association_replay_required")
    return AssociationFlowResult(intent.submitted, {})


def _unchanged_association_result(
    flow: Any,
    intent: AssociationIntent,
) -> AssociationFlowResult:
    """Keep unrelated options usable while replaying any known config chain."""
    protected = _ready_protected_store(flow)
    if protected is None:
        return AssociationFlowResult(intent.submitted, {})
    _protected_store, loaded = protected
    if not isinstance(loaded.data, dict):
        return _association_error(intent.form_input, "association_unavailable")
    replay_state = _replay_pending_projection(flow, loaded)
    if replay_state not in {
        None,
        AssociationApplyState.CONFIG_ALREADY_CURRENT,
    }:
        return _association_error(intent.form_input, "association_replay_required")
    return AssociationFlowResult(intent.submitted, {})


def _independent_original_entry(
    intent: AssociationIntent,
    data: dict[str, Any],
    affected_references: tuple[str, ...],
) -> tuple[str | None, AssociationFlowResult | None]:
    """Require known history to match all exact references, never retarget it."""
    if intent.old.mode is AssociationMode.VERIFIED:
        return None, None
    known_original = has_known_original_safety_record(data, intent.rc_entry_id)
    original_entry = original_keymaster_entry_for_references(
        data, intent.rc_entry_id, affected_references
    )
    if known_original is None or (
        known_original and original_entry != intent.keymaster_entry_id
    ):
        return None, _association_error(
            intent.form_input,
            "association_conflict",
        )
    return original_entry, None


def _replay_pending_projection(
    flow: Any, loaded: ProtectionLoadResult
) -> AssociationApplyState | None:
    """Replay only the exact durable transaction chain, if one is present."""
    transactions = pending_transactions(loaded)
    if transactions is None:
        return AssociationApplyState.CONFIG_REPLAY_REQUIRED
    if not transactions:
        return None
    return replay_pending_association_transactions(
        flow.hass,
        transactions,
        entry_ids=frozenset({flow.config_entry.entry_id}),
    )


def _build_intent(
    flow: Any, user_input: dict[str, Any]
) -> AssociationIntent | AssociationFlowResult:
    """Validate form values and association transition policy."""
    submitted = dict(user_input)
    attest_same_lock = submitted.pop(CONF_ASSOCIATION_ATTEST_SAME_LOCK, False)
    selection = submitted.pop(
        CONF_ASSOCIATION_ENTRY_CHOICE, ASSOCIATION_CHOICE_NO_CHANGE
    )
    if not isinstance(selection, str) or not isinstance(attest_same_lock, bool):
        return _association_error(user_input, "invalid_association")

    entry: ConfigEntry = flow.config_entry
    old = AssociationTuple.from_config(entry.data)
    if old is None:
        return _invalid_association_result(
            flow, user_input, submitted, selection, attest_same_lock
        )
    legacy_selection = _submitted_legacy_selection(flow, user_input, old)
    if legacy_selection is None:
        return _association_error(user_input, "invalid_association")
    legacy_present, legacy_raw = legacy_selection
    target = _requested_target(flow, selection, old, user_input)
    if isinstance(target, AssociationFlowResult):
        return target
    mode, keymaster_entry_id = target
    intent = AssociationIntent(
        entry.entry_id,
        user_input,
        submitted,
        old,
        mode,
        keymaster_entry_id,
        legacy_present,
        legacy_raw,
        attest_same_lock,
    )

    if mode is AssociationMode.VERIFIED and configured_lock_entry(legacy_raw) is None:
        return _association_error(
            user_input,
            "association_conflict",
            field=CONF_LOCK_ENTRY,
        )

    if not intent.changes_tuple:
        if attest_same_lock:
            return _field_error(
                user_input,
                CONF_ASSOCIATION_ATTEST_SAME_LOCK,
                "attestation_unused",
            )
        return intent
    return intent


def _invalid_association_result(
    flow: Any,
    user_input: dict[str, Any],
    submitted: dict[str, Any],
    selection: str,
    attest_same_lock: bool,
) -> AssociationFlowResult:
    """Keep malformed association evidence while permitting unrelated options."""
    if selection != ASSOCIATION_CHOICE_NO_CHANGE:
        return _association_error(user_input, "association_invalid_history")
    if attest_same_lock:
        return _field_error(
            user_input, CONF_ASSOCIATION_ATTEST_SAME_LOCK, "attestation_unused"
        )
    raw = flow.config_entry.data.get(CONF_LOCK_ENTRY)
    if raw is not None and not isinstance(raw, str):
        return _association_error(
            user_input, "association_invalid_history", field=CONF_LOCK_ENTRY
        )
    if CONF_LOCK_ENTRY in user_input:
        expected = (
            LOCK_ENTRY_NONE
            if raw is None or raw == LOCK_ENTRY_NONE
            else lock_entry_convert(flow.hass, raw, False)
            if isinstance(raw, str)
            else None
        )
        if expected is None or user_input[CONF_LOCK_ENTRY] != expected:
            return _association_error(
                user_input, "association_invalid_history", field=CONF_LOCK_ENTRY
            )
    return AssociationFlowResult(submitted, {})


def _requested_target(
    flow: Any,
    selection: str,
    old: AssociationTuple,
    user_input: dict[str, Any],
) -> tuple[AssociationMode, str | None] | AssociationFlowResult:
    """Resolve the selected ID against current Keymaster config entries."""
    if selection == ASSOCIATION_CHOICE_NO_CHANGE:
        return old.mode, old.verified_keymaster_entry_id
    if selection == ASSOCIATION_CHOICE_LOCKLESS:
        return AssociationMode.EXPLICIT_LOCKLESS, None
    if (
        old.mode is AssociationMode.VERIFIED
        and selection == old.verified_keymaster_entry_id
    ):
        # A missing or disabled current association must not block unrelated
        # options; only a newly selected candidate is validated here.
        return old.mode, old.verified_keymaster_entry_id
    candidate = flow.hass.config_entries.async_get_entry(selection)
    if (
        candidate is None
        or candidate.domain != LOCK_MANAGER
        or candidate.disabled_by is not None
    ):
        return _field_error(
            user_input,
            CONF_ASSOCIATION_ENTRY_CHOICE,
            "invalid_candidate",
        )
    return AssociationMode.VERIFIED, selection


def _ready_protected_store(
    flow: Any,
) -> tuple[Any, ProtectionLoadResult] | None:
    """Return only the current READY v2 store snapshot."""
    return ready_protected_store(flow.hass)


def _submitted_legacy_selection(
    flow: Any,
    user_input: dict[str, Any],
    current: AssociationTuple,
) -> tuple[bool, str | None] | None:
    """Convert the legacy title selector without inferring Keymaster identity."""
    if CONF_LOCK_ENTRY not in user_input:
        return (
            current.legacy_lock_selection_present,
            current.legacy_lock_selection_raw,
        )
    selected = user_input[CONF_LOCK_ENTRY]
    if selected is None or selected == LOCK_ENTRY_NONE:
        if not current.legacy_lock_selection_present and selected == LOCK_ENTRY_NONE:
            return False, None
        return True, None
    if not isinstance(selected, str):
        return None
    return True, lock_entry_convert(flow.hass, selected, True)


def _association_error(
    user_input: dict[str, Any],
    error: str,
    *,
    field: str = CONF_ASSOCIATION_ENTRY_CHOICE,
) -> AssociationFlowResult:
    """Return a sanitized error while retaining the submitted form values."""
    return _field_error(user_input, field, error)


def _field_error(
    user_input: dict[str, Any], field: str, error: str
) -> AssociationFlowResult:
    """Build one single-field validation result."""
    return AssociationFlowResult(user_input, {field: error})
