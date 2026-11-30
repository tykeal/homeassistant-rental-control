# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Repair flows for Rental Control issues."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import SelectSelector
from homeassistant.helpers.selector import SelectSelectorConfig
from homeassistant.helpers.selector import SelectSelectorMode
import probatio

from .allocator.associations import AssociationMode
from .allocator.associations import AssociationTuple
from .allocator.entry_info import entry_name
from .config_flow_helpers.association import apply_association_selection
from .config_flow_helpers.association_choices import association_choice_options
from .config_flow_helpers.association_choices import legacy_keymaster_entry_id
from .config_flow_helpers.availability import protected_association_backend_registered
from .const import ASSOCIATION_CHOICE_LOCKLESS
from .const import CONF_ASSOCIATION_ATTEST_SAME_LOCK
from .const import CONF_ASSOCIATION_ENTRY_CHOICE
from .const import CONF_ASSOCIATION_GENERATION
from .const import CONF_ASSOCIATION_MODE
from .const import CONF_ASSOCIATION_TRANSACTION_ID
from .const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from .const import DOMAIN
from .coordinator_helpers.keymaster_version_issue import ASSOCIATION_ISSUE_PREFIX

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.

_STEP_ID = "associate"
_FORM_FIELDS = frozenset(
    {CONF_ASSOCIATION_ENTRY_CHOICE, CONF_ASSOCIATION_ATTEST_SAME_LOCK}
)
_TUPLE_KEYS = (
    CONF_ASSOCIATION_MODE,
    CONF_ASSOCIATION_GENERATION,
    CONF_ASSOCIATION_TRANSACTION_ID,
    CONF_VERIFIED_KEYMASTER_ENTRY_ID,
)


@dataclass(frozen=True, slots=True)
class _AssociationFlowSurface:
    """The flow attributes consumed by the shared association handler."""

    hass: HomeAssistant
    config_entry: ConfigEntry


class KeymasterAssociationRepairFlow(RepairsFlow):
    """Select the verified Keymaster entry for a legacy-unresolved entry."""

    def __init__(self, entry_id: str | None) -> None:
        """Remember the Rental Control entry named by the issue."""
        self._entry_id = entry_id
        # Tuple this flow's commit would project, kept when a commit asked
        # for replay so a later projection can still be finalized here.
        self._pending: tuple[AssociationMode, str | None, int] | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        """Ignore the manager-supplied issue payload and show the form."""
        return await self.async_step_associate()

    async def async_step_associate(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Commit a selection through the options-flow association path."""
        entry_or_abort = self._loaded_entry()
        if not isinstance(entry_or_abort, ConfigEntry):
            return entry_or_abort
        entry = entry_or_abort
        association = AssociationTuple.from_config(entry.data)
        if self._pending_is_current(association):
            return self._finish(entry)
        if (
            association is None
            or association.mode is not AssociationMode.LEGACY_UNRESOLVED
        ):
            return self.async_abort(reason="no_longer_unresolved")
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._apply(entry, association, user_input)
            current = AssociationTuple.from_config(entry.data)
            if self._pending_is_current(current):
                return self._finish(entry)
            if not errors and (
                current is None or current.mode is AssociationMode.LEGACY_UNRESOLVED
            ):
                errors = {CONF_ASSOCIATION_ENTRY_CHOICE: "invalid_association"}
            if not errors:
                return self._finish(entry)
        return self.async_show_form(
            step_id=_STEP_ID,
            data_schema=_association_schema(self.hass, entry, user_input),
            errors=errors,
            description_placeholders={
                "entry_name": entry_name(self.hass, entry.entry_id)
            },
        )

    async def _apply(
        self,
        entry: ConfigEntry,
        association: AssociationTuple,
        user_input: dict[str, Any],
    ) -> dict[str, str]:
        """Run the shared association handler and map its form errors."""
        choice = user_input.get(CONF_ASSOCIATION_ENTRY_CHOICE)
        selection = {
            CONF_ASSOCIATION_ENTRY_CHOICE: choice,
            CONF_ASSOCIATION_ATTEST_SAME_LOCK: user_input.get(
                CONF_ASSOCIATION_ATTEST_SAME_LOCK, False
            ),
        }
        if not protected_association_backend_registered(self.hass):
            return {CONF_ASSOCIATION_ENTRY_CHOICE: "association_unavailable"}
        result = await apply_association_selection(
            _AssociationFlowSurface(self.hass, entry), selection
        )
        errors = {
            key if key in _FORM_FIELDS else "base": value
            for key, value in result.errors.items()
        }
        if "association_replay_required" in errors.values() and isinstance(choice, str):
            lockless = choice == ASSOCIATION_CHOICE_LOCKLESS
            self._pending = (
                AssociationMode.EXPLICIT_LOCKLESS
                if lockless
                else AssociationMode.VERIFIED,
                None if lockless else choice,
                association.association_generation + 1,
            )
        return errors

    def _pending_is_current(self, association: AssociationTuple | None) -> bool:
        """Return whether this flow's replayed commit is now projected."""
        return (
            self._pending is not None
            and association is not None
            and (
                association.mode,
                association.verified_keymaster_entry_id,
                association.association_generation,
            )
            == self._pending
        )

    def _finish(self, entry: ConfigEntry) -> Any:
        """Mirror an unchanged Options save, then complete the repair."""
        # The update listener reconfigures the coordinator exactly as the
        # Options path does; keep any Options save it has not yet consumed.
        self.hass.config_entries.async_update_entry(
            entry,
            options={
                key: value
                for key, value in {**entry.data, **entry.options}.items()
                if key not in _TUPLE_KEYS
            },
        )
        return self.async_create_entry(data={})

    def _loaded_entry(self) -> ConfigEntry | Any:
        """Return the loaded Rental Control entry, or an abort result."""
        entry = (
            self.hass.config_entries.async_get_entry(self._entry_id)
            if isinstance(self._entry_id, str)
            else None
        )
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="entry_not_found")
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        return entry


def _association_schema(
    hass: HomeAssistant,
    entry: ConfigEntry,
    user_input: dict[str, Any] | None,
) -> probatio.Schema:
    """Offer Keymaster entries by title plus explicit lockless operation."""
    association = AssociationTuple.from_config(entry.data)
    default = (
        legacy_keymaster_entry_id(hass, association.legacy_lock_selection_raw)
        if association is not None
        else None
    )
    submitted = user_input or {}
    default = submitted.get(CONF_ASSOCIATION_ENTRY_CHOICE, default)
    choice_key = (
        probatio.Required(CONF_ASSOCIATION_ENTRY_CHOICE, default=default)
        if isinstance(default, str)
        else probatio.Required(CONF_ASSOCIATION_ENTRY_CHOICE)
    )
    return probatio.Schema(
        {
            choice_key: SelectSelector(
                SelectSelectorConfig(
                    options=association_choice_options(hass, include_no_change=False),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_ASSOCIATION_ENTRY_CHOICE,
                )
            ),
            probatio.Optional(
                CONF_ASSOCIATION_ATTEST_SAME_LOCK,
                default=bool(submitted.get(CONF_ASSOCIATION_ATTEST_SAME_LOCK, False)),
            ): cv.boolean,
        }
    )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow for a legacy-unresolved Keymaster association."""
    entry_id = data.get("entry_id") if isinstance(data, dict) else None
    if not isinstance(entry_id, str) and issue_id.startswith(ASSOCIATION_ISSUE_PREFIX):
        entry_id = issue_id[len(ASSOCIATION_ISSUE_PREFIX) :]
    return KeymasterAssociationRepairFlow(
        entry_id if isinstance(entry_id, str) else None
    )
