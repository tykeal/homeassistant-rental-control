# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the Keymaster lock Repair Fix flows."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry
from homeassistant.setup import async_setup_component

from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.const import ASSOCIATION_CHOICE_DECIDE_LATER
from custom_components.rental_control.const import ASSOCIATION_CHOICE_LOCKLESS
from custom_components.rental_control.const import CONF_ASSOCIATION_ENTRY_CHOICE
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers import (
    keymaster_version_issue as issues,
)

from tests.integration.test_lock_choice import _keymaster
from tests.integration.test_lock_choice import _owner_locks
from tests.integration.test_lock_choice import _seeded
from tests.integration.test_lock_link_transition import _LEGACY_FRONT
from tests.integration.test_lock_link_transition import E
from tests.integration.test_lock_link_transition import _owner
from tests.integration.test_lock_link_transition import _verified

_NOTIFY = (
    "custom_components.rental_control.config_flow_helpers.association.async_create"
)


async def _start(hass: Any, prefix: str, translation_key: str) -> dict[str, Any]:
    """Raise one Repair for the seeded entry and open its Fix flow."""
    issues._report_entry_repairs(hass, prefix, translation_key, {E})
    assert await async_setup_component(hass, "repairs", {})
    hass.config.components.add(DOMAIN)
    manager = hass.data["repairs"]["flow_manager"]
    result: dict[str, Any] = await manager.async_init(
        DOMAIN, context={"issue_id": f"{prefix}{E}"}
    )
    return result


async def _submit(hass: Any, flow_id: str, choice: str) -> dict[str, Any]:
    """Submit one lock choice to an open Fix flow."""
    with patch(_NOTIFY):
        result: dict[str, Any] = await hass.data["repairs"][
            "flow_manager"
        ].async_configure(flow_id, {CONF_ASSOCIATION_ENTRY_CHOICE: choice})
    return result


def _field(result: dict[str, Any]) -> tuple[list[str], Any, list[dict[str, str]]]:
    """Return the form's field names, the lock default and the lock options."""
    schema = result["data_schema"].schema
    (key,) = schema
    options = schema[key].config["options"]
    return [str(name) for name in schema], key.default(), options


def _issue(hass: Any, prefix: str) -> Any:
    """Return the entry's Repair for a prefix, if it is still open."""
    return async_get_issue_registry(hass).async_get_issue(DOMAIN, f"{prefix}{E}")


async def test_unlinked_upgrade_fix_shows_only_the_preselected_lock(
    hass: Any, tmp_path: Path
) -> None:
    """The Fix shows the lock field alone, pre-selected, for an unloaded entry."""
    allocator, _store, entry = await _seeded(
        hass, tmp_path, _LEGACY_FRONT, [("1111", _owner(E, "booking", "front_door", 3))]
    )
    _keymaster(hass, "km-front", "Front Door", "Front Door")
    prefix = issues.ASSOCIATION_ISSUE_PREFIX

    result = await _start(hass, prefix, "keymaster_association_repair")

    assert result["type"] is FlowResultType.FORM
    names, default, options = _field(result)
    assert names == [CONF_ASSOCIATION_ENTRY_CHOICE]
    assert default == "km-front"
    assert ASSOCIATION_CHOICE_DECIDE_LATER in [option["value"] for option in options]

    result = await _submit(hass, result["flow_id"], "km-front")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    linked = AssociationTuple.from_config(entry.data)
    assert linked is not None
    assert linked.mode is AssociationMode.VERIFIED
    assert _owner_locks(allocator) == {"booking": "km-front"}
    assert _issue(hass, prefix) is None


async def test_decide_later_keeps_the_repair(hass: Any, tmp_path: Path) -> None:
    """Decide later closes the Fix without linking and the Repair stays."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _LEGACY_FRONT)
    _keymaster(hass, "km-front", "Front Door", "Front Door")
    prefix = issues.ASSOCIATION_ISSUE_PREFIX
    result = await _start(hass, prefix, "keymaster_association_repair")

    result = await _submit(hass, result["flow_id"], ASSOCIATION_CHOICE_DECIDE_LATER)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "lock_unchanged"
    assert AssociationTuple.from_config(entry.data) == _LEGACY_FRONT
    assert _issue(hass, prefix) is not None


async def test_removed_lock_fix_never_picks_a_same_name_replacement(
    hass: Any, tmp_path: Path
) -> None:
    """The removed lock stays selected; another lock can then be chosen."""
    allocator, _store, entry = await _seeded(
        hass,
        tmp_path,
        _verified("km-gone"),
        [("1111", _owner(E, "booking", "km-gone", 3))],
    )
    _keymaster(hass, "km-new", "Front Door", "Front Door")
    prefix = issues.REMOVED_ENTRY_ISSUE_PREFIX

    result = await _start(hass, prefix, "keymaster_selected_entry_removed")

    names, default, options = _field(result)
    assert names == [CONF_ASSOCIATION_ENTRY_CHOICE]
    assert default == "km-gone"
    labels = {option["value"]: option["label"] for option in options}
    assert labels["km-gone"].endswith("(removed)")
    assert ASSOCIATION_CHOICE_DECIDE_LATER not in labels

    result = await _submit(hass, result["flow_id"], "km-new")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    linked = AssociationTuple.from_config(entry.data)
    assert linked is not None
    assert linked.verified_keymaster_entry_id == "km-new"
    assert _owner_locks(allocator) == {}
    assert _issue(hass, prefix) is None


async def test_removed_lock_fix_accepts_calendar_only(
    hass: Any, tmp_path: Path
) -> None:
    """Choosing calendar only resolves the removed-lock Repair."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _verified("km-gone"))
    prefix = issues.REMOVED_ENTRY_ISSUE_PREFIX
    result = await _start(hass, prefix, "keymaster_selected_entry_removed")

    result = await _submit(hass, result["flow_id"], ASSOCIATION_CHOICE_LOCKLESS)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    linked = AssociationTuple.from_config(entry.data)
    assert linked is not None
    assert linked.mode is AssociationMode.EXPLICIT_LOCKLESS
    assert _issue(hass, prefix) is None


async def test_resubmitting_the_removed_lock_keeps_the_repair(
    hass: Any, tmp_path: Path
) -> None:
    """Keeping the removed lock closes the Fix and leaves the Repair open."""
    _allocator, _store, entry = await _seeded(hass, tmp_path, _verified("km-gone"))
    prefix = issues.REMOVED_ENTRY_ISSUE_PREFIX
    result = await _start(hass, prefix, "keymaster_selected_entry_removed")

    result = await _submit(hass, result["flow_id"], "km-gone")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "lock_unchanged"
    assert _issue(hass, prefix) is not None


async def test_fix_aborts_when_nothing_needs_fixing(hass: Any, tmp_path: Path) -> None:
    """A Repair whose condition already cleared aborts with no_longer_needed."""
    await _seeded(hass, tmp_path, _verified("km-front"))
    _keymaster(hass, "km-front", "Front Door", "Front Door")

    for prefix, key in (
        (issues.ASSOCIATION_ISSUE_PREFIX, "keymaster_association_repair"),
        (issues.REMOVED_ENTRY_ISSUE_PREFIX, "keymaster_selected_entry_removed"),
    ):
        result = await _start(hass, prefix, key)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "no_longer_needed"
