# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Exercise explicit Keymaster association and legacy attestation choices."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator.association_transactions import (
    association_storage_record,
)
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.allocator.models import ProtectionLoadResult
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.config_flow_helpers.association import (
    apply_association_selection,
)
from custom_components.rental_control.const import ASSOCIATION_CHOICE_LOCKLESS
from custom_components.rental_control.const import ASSOCIATION_CHOICE_NO_CHANGE
from custom_components.rental_control.const import CONF_ASSOCIATION_ATTEST_SAME_LOCK
from custom_components.rental_control.const import CONF_ASSOCIATION_ENTRY_CHOICE
from custom_components.rental_control.const import CONF_ASSOCIATION_GENERATION
from custom_components.rental_control.const import CONF_ASSOCIATION_MODE
from custom_components.rental_control.const import CONF_ASSOCIATION_TRANSACTION_ID
from custom_components.rental_control.const import CONF_LOCK_ENTRY
from custom_components.rental_control.const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import LOCK_ENTRY_NONE
from custom_components.rental_control.const import LOCK_MANAGER
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers import keymaster_version_issue

_TX = "a" * 32


class _ProtectedStore:
    """Capture config-flow commits at the protected acknowledgement boundary."""

    def __init__(
        self,
        references: tuple[str, ...] = ("owner-reference",),
    ) -> None:
        """Create a valid synthetic current v2 snapshot."""
        self.authorization_state = ProtectionAuthorizationState.READY
        self.references = references
        self.envelopes: list[dict[str, Any]] = []
        self.loaded_result = ProtectionLoadResult(
            ProtectionLoadState.VALID_V2,
            transaction_id=_TX,
            generation=1,
            data=_v2_data(),
        )

    def association_references_for_entry(self, _entry_id: str) -> tuple[str, ...]:
        """Return synthetic opaque references, never reservation data."""
        return self.references

    async def async_commit(self, envelope: dict[str, Any]) -> ProtectionLoadResult:
        """Acknowledge the exact target envelope and capture its audit record."""
        self.envelopes.append(envelope)
        data = envelope["data"]
        result = ProtectionLoadResult(
            ProtectionLoadState.VALID_V2,
            transaction_id=data["transaction_id"],
            generation=data["generation"],
            data=data,
        )
        self.loaded_result = result
        return result


def _v2_data() -> dict[str, Any]:
    """Build the complete empty v2 safety envelope used by flow tests."""
    return {
        "schema_version": 1,
        "transaction_id": _TX,
        "generation": 1,
        "ledger": {
            "schema_version": 1,
            "updated_at": "2026-11-21T00:00:00+00:00",
            "code_ref_salt": "salt",
            "records": [],
            "announced_conflicts": {},
        },
        "associations": [],
        "attestations": [],
        "pending_fences": [],
        "holds": [],
        "tombstones": [],
        "pending_config": [],
    }


def _entry(hass, *, mode: AssociationMode = AssociationMode.LEGACY_UNRESOLVED):
    """Add a Rental Control entry with a legacy Keymaster selector."""
    data: dict[str, Any] = {CONF_LOCK_ENTRY: "lock.front_door"}
    if mode is AssociationMode.VERIFIED:
        data.update(
            {
                CONF_VERIFIED_KEYMASTER_ENTRY_ID: "km-a",
                CONF_ASSOCIATION_GENERATION: 1,
                CONF_ASSOCIATION_TRANSACTION_ID: "b" * 32,
                CONF_ASSOCIATION_MODE: mode.value,
            }
        )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Rental",
        data=data,
        entry_id="rc-entry",
    )
    entry.add_to_hass(hass)
    return entry


def _candidate(hass, entry_id: str = "km-a", *, disabled: bool = False) -> None:
    """Add a real Keymaster-domain config entry candidate."""
    MockConfigEntry(
        domain=LOCK_MANAGER,
        title="Front Door",
        data={"lockname": "lock.front_door"},
        entry_id=entry_id,
        disabled_by=ConfigEntryDisabler.USER if disabled else None,
    ).add_to_hass(hass)


def _flow(hass, entry):
    """Provide the minimal flow surface consumed by the handler."""
    store = _ProtectedStore()
    association = AssociationTuple.from_config(entry.data)
    if association is not None and association.mode is AssociationMode.VERIFIED:
        store.loaded_result.data["associations"] = [
            association_storage_record(entry.entry_id, association)
        ]
    hass.data.setdefault(DOMAIN, {})[PROTECTED_REGISTRY_STORE] = store
    return SimpleNamespace(hass=hass, config_entry=entry), store


async def test_lockless_selection_remains_distinct_and_never_attests(hass) -> None:
    """Explicit locklessness is a committed mode, not legacy '(none)'."""
    entry = _entry(hass)
    flow, store = _flow(hass, entry)

    result = await apply_association_selection(
        flow,
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: ASSOCIATION_CHOICE_LOCKLESS,
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: "Front Door",
        },
    )

    assert not result.errors
    association = AssociationTuple.from_config(entry.data)
    assert association is not None
    assert association.mode is AssociationMode.EXPLICIT_LOCKLESS
    assert association.verified_keymaster_entry_id is None
    assert store.envelopes[0]["data"]["attestations"] == []


async def test_verified_selection_cannot_leave_runtime_lockless(hass) -> None:
    """A verified association cannot coexist with the lockless runtime selector."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Lockless Rental",
        data={
            CONF_LOCK_ENTRY: LOCK_ENTRY_NONE,
            CONF_VERIFIED_KEYMASTER_ENTRY_ID: None,
            CONF_ASSOCIATION_GENERATION: 1,
            CONF_ASSOCIATION_TRANSACTION_ID: "c" * 32,
            CONF_ASSOCIATION_MODE: AssociationMode.EXPLICIT_LOCKLESS.value,
        },
        entry_id="rc-explicit-lockless",
    )
    entry.add_to_hass(hass)
    _candidate(hass)
    flow, store = _flow(hass, entry)
    current = AssociationTuple.from_config(entry.data)
    assert current is not None
    store.loaded_result.data["associations"] = [
        association_storage_record(entry.entry_id, current)
    ]
    store.references = ()

    result = await apply_association_selection(
        flow,
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: "km-a",
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: LOCK_ENTRY_NONE,
        },
    )

    assert result.errors == {CONF_LOCK_ENTRY: "association_conflict"}
    assert not store.envelopes
    association = AssociationTuple.from_config(entry.data)
    assert association is not None
    assert association.mode is AssociationMode.EXPLICIT_LOCKLESS


async def test_known_association_reselects_with_old_work_held_to_original(hass) -> None:
    """Selecting B changes future association but keeps existing work with A."""
    entry = _entry(hass, mode=AssociationMode.VERIFIED)
    _candidate(hass, "km-a")
    _candidate(hass, "km-b")
    flow, store = _flow(hass, entry)

    result = await apply_association_selection(
        flow,
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: "km-b",
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: "Front Door",
        },
    )

    assert not result.errors
    assert entry.data[CONF_VERIFIED_KEYMASTER_ENTRY_ID] == "km-b"
    holds = store.envelopes[0]["data"]["holds"]
    assert len(holds) == 1
    assert holds[0]["original_km_entry_id"] == "km-a"
    assert holds[0]["selected_keymaster_entry_id"] == "km-b"
    assert holds[0]["claim_references"] == ["owner-reference"]
    assert store.envelopes[0]["data"]["attestations"] == []


async def test_missing_and_disabled_candidates_are_rejected(hass) -> None:
    """Candidate values are revalidated against live Keymaster entries."""
    entry = _entry(hass)
    _candidate(hass, "km-disabled", disabled=True)
    flow, store = _flow(hass, entry)

    for candidate in ("missing", "km-disabled"):
        result = await apply_association_selection(
            flow,
            {
                CONF_ASSOCIATION_ENTRY_CHOICE: candidate,
                CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
                CONF_LOCK_ENTRY: "Front Door",
            },
        )
        assert result.errors[CONF_ASSOCIATION_ENTRY_CHOICE] == "invalid_candidate"

    assert not store.envelopes


async def test_no_change_keeps_legacy_unresolved_and_does_not_commit(hass) -> None:
    """A blank choice is not an implicit migration or lockless assertion."""
    entry = _entry(hass)
    _candidate(hass)
    flow, store = _flow(hass, entry)

    result = await apply_association_selection(
        flow,
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: ASSOCIATION_CHOICE_NO_CHANGE,
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: "Front Door",
        },
    )

    assert not result.errors
    association = AssociationTuple.from_config(entry.data)
    assert association is not None
    assert association.mode is AssociationMode.LEGACY_UNRESOLVED
    assert not store.envelopes


async def test_existing_disabled_association_does_not_block_unrelated_options(
    hass,
) -> None:
    """An unchanged disabled entry is not mistaken for a new selection."""
    entry = _entry(hass, mode=AssociationMode.VERIFIED)
    _candidate(hass, "km-a", disabled=True)
    flow, store = _flow(hass, entry)

    result = await apply_association_selection(
        flow,
        {
            CONF_ASSOCIATION_ENTRY_CHOICE: "km-a",
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: False,
            CONF_LOCK_ENTRY: "Front Door",
            "unrelated_option": "changed",
        },
    )

    assert not result.errors
    assert result.user_input["unrelated_option"] == "changed"
    assert not store.envelopes


async def _start_repair(hass, issue_id: str) -> Any:
    """Open the Repair fix flow through Home Assistant's repairs manager."""
    assert await async_setup_component(hass, "repairs", {})
    hass.config.components.add(DOMAIN)
    return await hass.data["repairs"]["flow_manager"].async_init(
        DOMAIN, context={"issue_id": issue_id}
    )


def _report_association_repair(hass, entry) -> str:
    """Raise the legacy-unresolved Repair exactly as reconciliation does."""
    keymaster_version_issue._report_entry_repairs(
        hass,
        keymaster_version_issue.ASSOCIATION_ISSUE_PREFIX,
        "keymaster_association_repair",
        {entry.entry_id},
    )
    return f"{keymaster_version_issue.ASSOCIATION_ISSUE_PREFIX}{entry.entry_id}"


@pytest.mark.parametrize(
    ("loaded", "data", "reason"),
    [
        (True, {"entry_id": "missing-entry"}, "entry_not_found"),
        (False, {"entry_id": "rc-entry"}, "entry_not_loaded"),
    ],
)
async def test_repair_fix_flow_aborts_for_missing_or_unloaded_entry(
    hass, loaded: bool, data: dict[str, Any], reason: str
) -> None:
    """A stale Repair aborts cleanly instead of touching configuration."""
    entry = _entry(hass)
    _candidate(hass)
    _flow_surface, store = _flow(hass, entry)
    if loaded:
        entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    issue_id = f"{keymaster_version_issue.ASSOCIATION_ISSUE_PREFIX}stale"
    async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        data=data,
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key="keymaster_association_repair",
    )
    try:
        result = await _start_repair(hass, issue_id)
    finally:
        entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert not store.envelopes
    assert async_get_issue_registry(hass).async_get_issue(DOMAIN, issue_id)
