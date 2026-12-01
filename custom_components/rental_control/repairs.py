# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Repair flows for Rental Control issues."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .allocator.associations import AssociationMode
from .allocator.associations import AssociationTuple
from .allocator.barrier_repairs import ADOPTION_BARRIER_ISSUE_PREFIX
from .allocator.entry_info import entry_name
from .allocator.entry_info import lock_label
from .allocator.singleton import get_allocator
from .config_flow_helpers.association import apply_lock_choice
from .config_flow_helpers.schemas import build_lock_choice_schema
from .const import ASSOCIATION_CHOICE_DECIDE_LATER
from .const import CONF_ASSOCIATION_ENTRY_CHOICE
from .const import CONF_PENDING_KEYMASTER_ENTRY_ID
from .const import DOMAIN
from .coordinator_helpers.keymaster_version_issue import ASSOCIATION_ISSUE_PREFIX
from .coordinator_helpers.keymaster_version_issue import REMOVED_ENTRY_ISSUE_PREFIX
from .helpers import configured_lock_entry

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.

_STEP_ID = "associate"


@dataclass(frozen=True, slots=True)
class _LockChoiceFlowSurface:
    """The flow attributes consumed by the shared lock-choice handler."""

    hass: HomeAssistant
    config_entry: ConfigEntry


class KeymasterLockRepairFlow(RepairsFlow):
    """Choose the Keymaster lock for an entry whose lock needs attention.

    It fixes an unlinked upgrade, a removed lock, or a lock whose unread
    codes pause new door codes (``barrier_lock``). The form is the Options
    lock field alone, so a Fix behaves exactly like changing the lock in
    Options. The entry does not need to be loaded.
    """

    def __init__(
        self,
        entry_id: str | None,
        *,
        removed_lock: bool,
        barrier_lock: str | None = None,
    ) -> None:
        """Remember the Rental Control entry and which Repair this fixes."""
        self._entry_id = entry_id
        self._removed_lock = removed_lock
        self._barrier_lock = barrier_lock

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        """Ignore the manager-supplied issue payload and show the form."""
        return await self.async_step_associate()

    async def async_step_associate(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Apply the chosen lock through the Options lock-choice path."""
        entry = (
            self.hass.config_entries.async_get_entry(self._entry_id)
            if isinstance(self._entry_id, str)
            else None
        )
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="entry_not_found")
        if not self._still_needed(entry):
            return self.async_abort(reason="no_longer_needed")
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input.get(CONF_ASSOCIATION_ENTRY_CHOICE)
            if choice == ASSOCIATION_CHOICE_DECIDE_LATER:
                return self.async_abort(reason="lock_unchanged")
            result = await apply_lock_choice(
                _LockChoiceFlowSurface(self.hass, entry),
                {CONF_ASSOCIATION_ENTRY_CHOICE: choice},
            )
            errors = result.errors
            if not errors:
                if self._still_needed(entry):
                    return self.async_abort(reason="lock_unchanged")
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id=_STEP_ID,
            data_schema=build_lock_choice_schema(
                self.hass, entry.entry_id, dict(entry.data), user_input
            ),
            errors=errors,
            description_placeholders={
                "entry_name": entry_name(self.hass, entry.entry_id),
                "lock_name": lock_label(self.hass, self._barrier_lock or ""),
            },
        )

    def _still_needed(self, entry: ConfigEntry) -> bool:
        """Return whether the condition this Repair reports still holds."""
        if self._barrier_lock is not None:
            allocator = get_allocator(self.hass)
            return (
                allocator is not None
                and allocator._readoption_barriers.get(entry.entry_id)
                == self._barrier_lock
            )
        association = AssociationTuple.from_config(entry.data)
        if association is None:
            return False
        if self._removed_lock:
            return (
                association.mode is AssociationMode.VERIFIED
                and association.verified_keymaster_entry_id is not None
                and self.hass.config_entries.async_get_entry(
                    association.verified_keymaster_entry_id
                )
                is None
            )
        return (
            association.mode is AssociationMode.LEGACY_UNRESOLVED
            and configured_lock_entry(association.legacy_lock_selection_raw) is not None
            and CONF_PENDING_KEYMASTER_ENTRY_ID not in entry.data
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the lock Fix flow for the Repair ``issue_id`` reports."""
    removed_lock = issue_id.startswith(REMOVED_ENTRY_ISSUE_PREFIX)
    entry_id = data.get("entry_id") if isinstance(data, dict) else None
    if issue_id.startswith(ADOPTION_BARRIER_ISSUE_PREFIX):
        lock_key = data.get("lock_key") if isinstance(data, dict) else None
        return KeymasterLockRepairFlow(
            entry_id if isinstance(entry_id, str) else None,
            removed_lock=False,
            barrier_lock=lock_key if isinstance(lock_key, str) and lock_key else "",
        )
    if not isinstance(entry_id, str):
        for prefix in (ASSOCIATION_ISSUE_PREFIX, REMOVED_ENTRY_ISSUE_PREFIX):
            if issue_id.startswith(prefix):
                entry_id = issue_id[len(prefix) :]
    return KeymasterLockRepairFlow(
        entry_id if isinstance(entry_id, str) else None,
        removed_lock=removed_lock,
    )
