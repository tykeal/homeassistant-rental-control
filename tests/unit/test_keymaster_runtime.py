# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Test the fail-closed Keymaster runtime association gate."""

from types import SimpleNamespace

import pytest

from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.registry_storage_models import (
    ProtectionAuthorizationState,
)
from custom_components.rental_control.const import CONF_LOCK_ENTRY
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.keymaster_runtime import (
    coordinator_code_publication_allowed,
)
from custom_components.rental_control.keymaster_runtime import derived_lock_name
from custom_components.rental_control.keymaster_runtime import keymaster_runtime_enabled
from custom_components.rental_control.keymaster_runtime import lock_link_changed
from custom_components.rental_control.keymaster_runtime import lock_tracking_key
from custom_components.rental_control.keymaster_runtime import (
    lockless_allocation_allowed,
)
from custom_components.rental_control.keymaster_runtime import (
    protected_legacy_unresolved,
)


def _association(mode: AssociationMode, selector: str | None) -> dict[str, object]:
    """Build persisted data for one committed association mode."""
    association = AssociationTuple(
        legacy_lock_selection_present=True,
        legacy_lock_selection_raw=selector,
        verified_keymaster_entry_id=(
            "keymaster-entry" if mode is AssociationMode.VERIFIED else None
        ),
        association_generation=1,
        association_transaction_id="a" * 32,
        mode=mode,
    )
    return association.merge_into_config({CONF_LOCK_ENTRY: selector})


def test_explicit_lockless_retained_selector_is_calendar_only() -> None:
    """An old selector cannot reactivate hardware for explicit locklessness."""
    assert not keymaster_runtime_enabled(
        _association(AssociationMode.EXPLICIT_LOCKLESS, "Front Door")
    )


def test_verified_runtime_uses_verified_association_not_selector_identity() -> None:
    """A differing but present legacy selector is not the physical target."""
    assert keymaster_runtime_enabled(
        _association(AssociationMode.VERIFIED, "Old accounting name")
    )


def test_verified_without_copy_uses_its_keymaster_entry() -> None:
    """A linked entry needs only its Keymaster entry ID, not a stored name."""
    assert keymaster_runtime_enabled(_association(AssociationMode.VERIFIED, None))


def test_malformed_association_metadata_fails_closed() -> None:
    """Unparseable committed metadata cannot fall back to a legacy selector."""
    assert not keymaster_runtime_enabled(
        {
            CONF_LOCK_ENTRY: "Front Door",
            "association_mode": "not-a-mode",
            "association_generation": 1,
        }
    )


@pytest.mark.parametrize("selector", [123, ["front"], {"lock": "front"}])
def test_malformed_legacy_selector_is_neither_a_lock_nor_lockless(
    selector: object,
) -> None:
    """Malformed legacy evidence cannot authorize hardware, issuance or display."""
    config = {CONF_LOCK_ENTRY: selector}
    entry = SimpleNamespace(data=config, entry_id="rc-entry")
    hass = SimpleNamespace(data={DOMAIN: {PROTECTED_REGISTRY_STORE: object()}})
    coordinator = SimpleNamespace(
        config_entry=entry,
        lockname="stale_previous_lock",
        keymaster_runtime_enabled=True,
        hass=hass,
    )
    assert not keymaster_runtime_enabled(
        config, legacy_runtime_lockname="stale_previous_lock"
    )
    assert protected_legacy_unresolved(coordinator)
    assert not lockless_allocation_allowed(hass, entry)
    assert not coordinator_code_publication_allowed(coordinator)


@pytest.mark.parametrize("selector", [None, "", "   ", "(none)"])
def test_valid_legacy_lockless_selectors_still_allow_allocation(
    selector: str | None,
) -> None:
    """Supported no-lock representations remain distinct from malformed values."""
    entry = SimpleNamespace(data={CONF_LOCK_ENTRY: selector}, entry_id="rc-entry")
    hass = SimpleNamespace(data={DOMAIN: {PROTECTED_REGISTRY_STORE: object()}})
    assert lockless_allocation_allowed(hass, entry)


def test_lockless_allocation_requires_acknowledged_committed_association() -> None:
    """Calendar-only entries allocate only under the matching durable tuple."""
    config = _association(AssociationMode.EXPLICIT_LOCKLESS, "old lock")
    entry = SimpleNamespace(data=config, entry_id="rc-entry")
    current = AssociationTuple.from_config(config)
    store = SimpleNamespace(
        association_for_entry=lambda _: current,
        authorization_state=ProtectionAuthorizationState.READY,
    )
    hass = SimpleNamespace(data={DOMAIN: {PROTECTED_REGISTRY_STORE: store}})
    assert lockless_allocation_allowed(hass, entry)
    store.association_for_entry = lambda _: None
    assert not lockless_allocation_allowed(hass, entry)
    store.authorization_state = ProtectionAuthorizationState.PROTECTIVE_UNKNOWN
    assert lockless_allocation_allowed(hass, entry)
    entry.data = {}
    assert lockless_allocation_allowed(hass, entry)


def test_lockless_association_lookup_failure_denies_allocation() -> None:
    """Lockless issuance fails closed if the protected association lookup fails."""
    config = _association(AssociationMode.EXPLICIT_LOCKLESS, "old lock")
    entry = SimpleNamespace(data=config, entry_id="rc-entry")

    def fail_lookup(_entry_id: str) -> None:
        """Model a protected store that cannot read the association."""
        raise OSError("association lookup unavailable")

    hass = SimpleNamespace(
        data={
            DOMAIN: {
                PROTECTED_REGISTRY_STORE: SimpleNamespace(
                    association_for_entry=fail_lookup,
                    authorization_state=ProtectionAuthorizationState.READY,
                )
            }
        }
    )

    assert not lockless_allocation_allowed(hass, entry)


def test_missing_config_blocks_protected_runtime_and_code_publication() -> None:
    """Malformed protected runtime cannot fall back to a constructed lock name."""
    coordinator = SimpleNamespace(
        config_entry=SimpleNamespace(data=None),
        lockname="front_door",
        hass=SimpleNamespace(data={DOMAIN: {PROTECTED_REGISTRY_STORE: object()}}),
    )
    assert protected_legacy_unresolved(coordinator)
    assert not coordinator_code_publication_allowed(coordinator)
    coordinator.hass.data[DOMAIN].clear()
    assert not protected_legacy_unresolved(coordinator)
    assert coordinator_code_publication_allowed(coordinator)


def _hass_with(*entries: SimpleNamespace) -> SimpleNamespace:
    """Build a hass stand-in that resolves the given config entries."""
    by_id = {entry.entry_id: entry for entry in entries}
    return SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=by_id.get))


def _keymaster(data: dict[str, object]) -> SimpleNamespace:
    """Build the linked Keymaster config entry stand-in."""
    return SimpleNamespace(entry_id="keymaster-entry", domain="keymaster", data=data)


@pytest.mark.parametrize(
    ("keymaster_data", "expected"),
    (
        ({"lockname": "Front Door"}, "Front Door"),
        ({"lockname": "  "}, None),
        ({}, None),
    ),
)
def test_derived_lock_name_reads_the_linked_keymaster_entry(
    keymaster_data: dict[str, object], expected: str | None
) -> None:
    """A verified link uses its Keymaster name, never a stale copy."""
    config = _association(AssociationMode.VERIFIED, "Stale Copy")
    hass = _hass_with(_keymaster(keymaster_data))

    assert derived_lock_name(hass, config) == expected


def test_derived_lock_name_falls_back_to_copy_when_entry_removed() -> None:
    """A removed Keymaster entry leaves only the stored copy."""
    config = _association(AssociationMode.VERIFIED, "Front Door")

    assert derived_lock_name(_hass_with(), config) == "Front Door"


def test_derived_lock_name_uses_copy_for_legacy_and_none_for_lockless() -> None:
    """Unresolved selections keep the copy; lockless entries have no name."""
    hass = _hass_with(_keymaster({"lockname": "Other"}))

    assert (
        derived_lock_name(
            hass, _association(AssociationMode.LEGACY_UNRESOLVED, "Front Door")
        )
        == "Front Door"
    )
    assert (
        derived_lock_name(
            hass, _association(AssociationMode.EXPLICIT_LOCKLESS, "Front Door")
        )
        is None
    )


@pytest.mark.parametrize(
    "mode",
    (
        AssociationMode.LEGACY_UNRESOLVED,
        AssociationMode.DISABLED,
        AssociationMode.MISSING,
        AssociationMode.AMBIGUOUS,
    ),
)
def test_lock_tracking_key_is_the_copy_slug_when_not_linked(
    mode: AssociationMode,
) -> None:
    """Entries that are not linked keep records under the copy's slug."""
    config = AssociationTuple(
        legacy_lock_selection_present=True,
        legacy_lock_selection_raw="Front Door",
        verified_keymaster_entry_id=(
            None if mode is AssociationMode.LEGACY_UNRESOLVED else "keymaster-entry"
        ),
        association_generation=1,
        association_transaction_id="a" * 32,
        mode=mode,
    ).merge_into_config({CONF_LOCK_ENTRY: "Front Door"})

    assert lock_tracking_key(config) == "front_door"


def test_lock_tracking_key_is_the_keymaster_entry_id_when_linked() -> None:
    """A linked entry's records follow its Keymaster entry, not its name."""
    config = _association(AssociationMode.VERIFIED, "Front Door")

    assert lock_tracking_key(config) == "keymaster-entry"
    config[CONF_LOCK_ENTRY] = "Renamed Door"
    assert lock_tracking_key(config) == "keymaster-entry"


def test_lock_tracking_key_is_none_when_lockless() -> None:
    """An explicitly lockless entry tracks no lock records."""
    config = _association(AssociationMode.EXPLICIT_LOCKLESS, "Front Door")

    assert lock_tracking_key(config) is None


def test_lock_link_changed_ignores_a_recommit_of_the_same_lock() -> None:
    """Only a different lock is a link change, not a new generation."""
    at_setup = AssociationTuple.from_config(
        _association(AssociationMode.VERIFIED, "Front Door")
    )
    assert at_setup is not None
    recommitted = AssociationTuple(
        legacy_lock_selection_present=True,
        legacy_lock_selection_raw="Renamed Door",
        verified_keymaster_entry_id="keymaster-entry",
        association_generation=2,
        association_transaction_id="b" * 32,
        mode=AssociationMode.VERIFIED,
    )
    switched = AssociationTuple(
        legacy_lock_selection_present=True,
        legacy_lock_selection_raw="Front Door",
        verified_keymaster_entry_id="other-keymaster",
        association_generation=2,
        association_transaction_id="b" * 32,
        mode=AssociationMode.VERIFIED,
    )

    assert not lock_link_changed(at_setup, recommitted)
    assert lock_link_changed(at_setup, switched)
    assert not lock_link_changed(None, switched)
    assert not lock_link_changed(at_setup, None)
