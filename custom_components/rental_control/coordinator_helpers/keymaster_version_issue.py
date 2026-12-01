# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Loaded Keymaster version issue reporting and selected-entry lifecycle."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Final

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.config_entries import ConfigEntry
from homeassistant.config_entries import ConfigEntryChange
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry
from homeassistant.util import slugify

from ..allocator.associations import AssociationMode
from ..allocator.associations import AssociationTuple
from ..allocator.entry_info import entry_name
from ..const import COORDINATOR
from ..const import DOMAIN
from ..const import LOCK_ENTRY_NONE
from ..const import LOCK_MANAGER
from ..const import PROTECTED_REGISTRY_STORE
from ..helpers import configured_lock_entry
from ..keymaster_operations import protected_registry_active
from ..keymaster_version import KeymasterVersionDiagnosis
from ..keymaster_version import KeymasterVersionStatus
from ..keymaster_version import diagnose_keymaster_version

_LOGGER = logging.getLogger(__name__)
_TRACKER_KEY: Final = "_keymaster_version_issue_tracker"
_ISSUE_PREFIX: Final = "keymaster_version_"
ASSOCIATION_ISSUE_PREFIX: Final = "keymaster_association_repair_"
_INVALID_ASSOCIATION_ISSUE_PREFIX: Final = "keymaster_association_invalid_"
_SELECTOR_ISSUE_PREFIX: Final = "keymaster_selector_repair_"
_REMOVED_ENTRY_ISSUE_PREFIX: Final = "keymaster_selected_entry_removed_"


def _report_entry_repairs(
    hass: HomeAssistant, prefix: str, translation_key: str, entry_ids: set[str]
) -> None:
    """Create one persistent issue for each affected entry.

    Only the legacy-unresolved association issue has a fix flow.
    """
    fixable = prefix == ASSOCIATION_ISSUE_PREFIX
    for entry_id in sorted(entry_ids):
        if hass.config_entries.async_get_entry(entry_id) is None:
            continue
        async_create_issue(
            hass,
            DOMAIN,
            f"{prefix}{entry_id}",
            config_entry_id=entry_id,
            data={"entry_id": entry_id} if fixable else None,
            is_fixable=fixable,
            is_persistent=True,
            issue_domain=DOMAIN,
            severity=IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders={"entry_name": entry_name(hass, entry_id)},
        )


def report_keymaster_version(hass: HomeAssistant, entry_id: str) -> None:
    """Report already-loaded version metadata independently from capabilities."""
    _report_diagnosis(hass, entry_id, diagnose_keymaster_version(hass))


def _report_diagnosis(
    hass: HomeAssistant,
    keymaster_entry_id: str,
    diagnosis: KeymasterVersionDiagnosis,
    *,
    log: bool = True,
) -> None:
    """Upsert one issue against the selected Keymaster config entry."""
    issue_id = f"{_ISSUE_PREFIX}{keymaster_entry_id}"
    if diagnosis.status is KeymasterVersionStatus.OUTSIDE_SUPPORT:
        version = diagnosis.version or "unknown"
        if log:
            _LOGGER.warning(
                "Loaded Keymaster version %s is below the tested support floor %s; "
                "version status alone does not block or authorize lock operations.",
                version,
                diagnosis.support_floor,
            )
        async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=keymaster_entry_id,
            is_fixable=False,
            is_persistent=True,
            issue_domain=DOMAIN,
            severity=IssueSeverity.WARNING,
            translation_key="keymaster_version_outside_support",
            translation_placeholders={
                "version": version,
                "support_floor": diagnosis.support_floor,
            },
        )
        return
    if diagnosis.status is KeymasterVersionStatus.UNKNOWN:
        if log:
            _LOGGER.warning(
                "Loaded Keymaster version could not be classified (%s); "
                "version status alone does not block or authorize lock operations.",
                diagnosis.reason,
            )
        async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=keymaster_entry_id,
            is_fixable=False,
            is_persistent=True,
            issue_domain=DOMAIN,
            severity=IssueSeverity.WARNING,
            translation_key="keymaster_version_unknown",
            translation_placeholders={
                "support_floor": diagnosis.support_floor,
            },
        )
        return
    async_delete_issue(hass, DOMAIN, issue_id)
    if log and diagnosis.status is KeymasterVersionStatus.DEVELOPMENT:
        _LOGGER.info(
            "Loaded Keymaster version is the allowed development placeholder; "
            "slot operations still require all independent safety checks."
        )


class KeymasterVersionIssueTracker:
    """Reconcile version issues only for active RC entries selecting Keymaster."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Subscribe to config-entry changes for load, unload, and selection."""
        self._hass = hass
        self._rc_entry_ids: set[str] = set()
        self._removed_selection_entry_ids: set[str] = set()
        self._rename_reloads: dict[str, str] = {}
        self._last_diagnoses: dict[
            str, tuple[KeymasterVersionStatus, str | None, str]
        ] = {}
        self._unsubscribe = async_dispatcher_connect(
            hass,
            SIGNAL_CONFIG_ENTRY_CHANGED,
            self._handle_config_entry_change,
        )

    def register(self, rc_entry_id: str) -> None:
        """Track an RC entry after its runtime coordinator is prepared."""
        self._rc_entry_ids.add(rc_entry_id)
        self.reconcile()

    def unregister(self, rc_entry_id: str) -> None:
        """Stop considering an RC entry and clear no-longer-selected issues."""
        self._rc_entry_ids.discard(rc_entry_id)
        self.reconcile()

    def stop(self) -> None:
        """Remove the shared config-entry listener."""
        self._unsubscribe()
        self._rc_entry_ids.clear()

    @callback
    def _handle_config_entry_change(
        self, change: ConfigEntryChange, entry: ConfigEntry
    ) -> None:
        """Reconcile on setup/load/unload and association data changes."""
        if (
            change is ConfigEntryChange.UPDATED
            and getattr(entry, "domain", None) == LOCK_MANAGER
        ):
            self._reload_renamed_lock_consumers(entry)
        self.reconcile()

    def _reload_renamed_lock_consumers(self, keymaster_entry: ConfigEntry) -> None:
        """Reload loaded RC entries whose linked Keymaster lock was renamed.

        Each RC entry is reloaded at most once per new lock name so a
        reload that does not settle the name cannot loop.
        """
        data = getattr(keymaster_entry, "data", None)
        raw_name = data.get("lockname") if isinstance(data, Mapping) else None
        if not isinstance(raw_name, str) or not raw_name.strip():
            return
        new_name = slugify(raw_name.strip())
        domain_data = self._hass.data.get(DOMAIN)
        if not isinstance(domain_data, dict):
            return
        for rc_entry_id in sorted(self._rc_entry_ids):
            rc_entry = self._hass.config_entries.async_get_entry(rc_entry_id)
            runtime = domain_data.get(rc_entry_id)
            if (
                rc_entry is None
                or rc_entry.state is not ConfigEntryState.LOADED
                or not isinstance(runtime, dict)
            ):
                continue
            association = AssociationTuple.from_config(rc_entry.data)
            if (
                association is None
                or association.mode is not AssociationMode.VERIFIED
                or association.verified_keymaster_entry_id != keymaster_entry.entry_id
            ):
                continue
            coordinator = runtime.get(COORDINATOR)
            if coordinator is None or not hasattr(coordinator, "lockname"):
                continue
            current = coordinator.lockname
            if current == new_name:
                self._rename_reloads.pop(rc_entry_id, None)
                continue
            if self._rename_reloads.get(rc_entry_id) == new_name:
                continue
            self._rename_reloads[rc_entry_id] = new_name
            _LOGGER.info(
                "Reloading %s for the renamed Keymaster lock",
                entry_name(self._hass, rc_entry_id),
            )
            self._hass.config_entries.async_schedule_reload(rc_entry_id)

    def reconcile(self) -> None:
        """Diagnose only loaded Keymaster entries selected by loaded RC entries."""
        domain_data = self._hass.data.get(DOMAIN)
        if not isinstance(domain_data, dict):
            return

        (
            selected_entry_ids,
            association_repair_entry_ids,
            selector_repair_entry_ids,
            invalid_association_entry_ids,
            removed_entry_ids,
        ) = self._collect_entry_issues(domain_data)
        entry_repairs = {
            ASSOCIATION_ISSUE_PREFIX: (
                "keymaster_association_repair",
                association_repair_entry_ids,
            ),
            _SELECTOR_ISSUE_PREFIX: (
                "keymaster_selector_repair",
                selector_repair_entry_ids,
            ),
            _INVALID_ASSOCIATION_ISSUE_PREFIX: (
                "keymaster_association_invalid",
                invalid_association_entry_ids,
            ),
            _REMOVED_ENTRY_ISSUE_PREFIX: (
                "keymaster_selected_entry_removed",
                removed_entry_ids,
            ),
        }
        current_ids = {_ISSUE_PREFIX: selected_entry_ids} | {
            prefix: entry_ids for prefix, (_key, entry_ids) in entry_repairs.items()
        }
        issue_registry = async_get_issue_registry(self._hass)
        for issue_domain, issue_id in tuple(issue_registry.issues):
            if issue_domain == DOMAIN and any(
                issue_id.startswith(prefix) and issue_id[len(prefix) :] not in ids
                for prefix, ids in current_ids.items()
            ):
                async_delete_issue(self._hass, DOMAIN, issue_id)

        for prefix, (translation_key, entry_ids) in entry_repairs.items():
            _report_entry_repairs(self._hass, prefix, translation_key, entry_ids)
        self._republish_removed_selection_changes(domain_data, removed_entry_ids)

        if not selected_entry_ids:
            self._last_diagnoses.clear()
            return
        diagnosis = diagnose_keymaster_version(self._hass)
        current_diagnosis = (
            diagnosis.status,
            diagnosis.version,
            diagnosis.reason,
        )
        for stale_entry_id in self._last_diagnoses.keys() - selected_entry_ids:
            self._last_diagnoses.pop(stale_entry_id, None)
        for keymaster_entry_id in sorted(selected_entry_ids):
            log = self._last_diagnoses.get(keymaster_entry_id) != current_diagnosis
            _report_diagnosis(self._hass, keymaster_entry_id, diagnosis, log=log)
            self._last_diagnoses[keymaster_entry_id] = current_diagnosis

    def _republish_removed_selection_changes(
        self, domain_data: dict[str, object], removed_entry_ids: set[str]
    ) -> None:
        """Rewrite sensor state when a selected entry is removed or restored."""
        changed = removed_entry_ids ^ self._removed_selection_entry_ids
        self._removed_selection_entry_ids = set(removed_entry_ids)
        for rc_entry_id in sorted(changed & self._rc_entry_ids):
            runtime = domain_data.get(rc_entry_id)
            coordinator = (
                runtime.get(COORDINATOR) if isinstance(runtime, dict) else None
            )
            update_listeners = getattr(coordinator, "async_update_listeners", None)
            if callable(update_listeners):
                update_listeners()

    def _collect_entry_issues(
        self, domain_data: dict[str, object]
    ) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
        """Gather current selections and association issues for loaded entries."""
        selected_entry_ids: set[str] = set()
        association_repair_entry_ids: set[str] = set()
        selector_repair_entry_ids: set[str] = set()
        invalid_association_entry_ids: set[str] = set()
        removed_entry_ids: set[str] = set()
        for rc_entry_id in tuple(self._rc_entry_ids):
            rc_entry = self._hass.config_entries.async_get_entry(rc_entry_id)
            runtime = domain_data.get(rc_entry_id)
            if (
                rc_entry is None
                or rc_entry.state is not ConfigEntryState.LOADED
                or not isinstance(runtime, dict)
            ):
                continue
            association = AssociationTuple.from_config(rc_entry.data)
            if association is None:
                invalid_association_entry_ids.add(rc_entry_id)
            if (
                association is not None
                and association.mode is AssociationMode.VERIFIED
                and configured_lock_entry(association.legacy_lock_selection_raw) is None
            ):
                selector_repair_entry_ids.add(rc_entry_id)
            if (
                association is not None
                and association.mode is AssociationMode.VERIFIED
                and association.verified_keymaster_entry_id is not None
                and self._hass.config_entries.async_get_entry(
                    association.verified_keymaster_entry_id
                )
                is None
            ):
                removed_entry_ids.add(rc_entry_id)
            if (
                association is not None
                and association.mode is AssociationMode.LEGACY_UNRESOLVED
                and association.legacy_lock_selection_present
                and association.legacy_lock_selection_raw not in (None, LOCK_ENTRY_NONE)
                and protected_registry_active(self._hass)
            ):
                association_repair_entry_ids.add(rc_entry_id)
            selected = _selected_loaded_keymaster_entry(self._hass, rc_entry)
            if selected is not None:
                selected_entry_ids.add(selected.entry_id)
        return (
            selected_entry_ids,
            association_repair_entry_ids,
            selector_repair_entry_ids,
            invalid_association_entry_ids,
            removed_entry_ids,
        )


def _selected_loaded_keymaster_entry(
    hass: HomeAssistant, rc_entry: ConfigEntry
) -> ConfigEntry | None:
    """Resolve the acknowledged selection without capability/readiness checks."""
    association = AssociationTuple.from_config(rc_entry.data)
    if (
        association is None
        or association.mode is not AssociationMode.VERIFIED
        or association.verified_keymaster_entry_id is None
    ):
        return None
    domain_data = hass.data.get(DOMAIN)
    store = (
        domain_data.get(PROTECTED_REGISTRY_STORE)
        if isinstance(domain_data, dict)
        else None
    )
    association_reader = getattr(store, "association_for_entry", None)
    if not callable(association_reader):
        return None
    try:
        if association_reader(rc_entry.entry_id) != association:
            return None
    except Exception:
        return None
    selected = hass.config_entries.async_get_entry(
        association.verified_keymaster_entry_id
    )
    if (
        selected is None
        or selected.domain != LOCK_MANAGER
        or selected.disabled_by is not None
        or selected.state is not ConfigEntryState.LOADED
    ):
        return None
    return selected


def register_keymaster_version_tracking(hass: HomeAssistant, rc_entry_id: str) -> None:
    """Register one loaded Rental Control entry with a shared issue tracker."""
    config_entries = getattr(hass, "config_entries", None)
    if not callable(getattr(config_entries, "async_get_entry", None)):
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not isinstance(domain_data, dict):
        return
    tracker = domain_data.get(_TRACKER_KEY)
    if not isinstance(tracker, KeymasterVersionIssueTracker):
        tracker = KeymasterVersionIssueTracker(hass)
        domain_data[_TRACKER_KEY] = tracker
    tracker.register(rc_entry_id)


def unregister_keymaster_version_tracking(
    hass: HomeAssistant, rc_entry_id: str
) -> None:
    """Unregister an unloaded or removed RC entry and stop an unused tracker."""
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return
    tracker = domain_data.get(_TRACKER_KEY)
    if not isinstance(tracker, KeymasterVersionIssueTracker):
        return
    tracker.unregister(rc_entry_id)
    if not tracker._rc_entry_ids:
        tracker.stop()
        if domain_data.get(_TRACKER_KEY) is tracker:
            domain_data.pop(_TRACKER_KEY)
