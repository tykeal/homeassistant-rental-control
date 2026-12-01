# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the Keymaster lock Repair Fix flows."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.issue_registry import async_delete_issue
from homeassistant.helpers.issue_registry import async_get as async_get_issue_registry
from homeassistant.setup import async_setup_component
import pytest

from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.associations import AssociationMode
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.barrier_repairs import (
    ADOPTION_BARRIER_ISSUE_PREFIX,
)
from custom_components.rental_control.allocator.barrier_repairs import barrier_issue_id
from custom_components.rental_control.allocator.barrier_repairs import (
    dismiss_barrier_repairs,
)
from custom_components.rental_control.allocator.lock_link_transition import LockLinkKind
from custom_components.rental_control.allocator.lock_link_transition import (
    LockLinkTarget,
)
from custom_components.rental_control.allocator.lock_link_transition import (
    async_commit_lock_link_transition,
)
from custom_components.rental_control.const import ALLOCATOR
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
from tests.integration.test_lock_link_transition import _read_lock
from tests.integration.test_lock_link_transition import _restart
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


async def _barrier_repair(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> DoorCodeAllocator:
    """Leave the disabled entry's barrier on Back Door after a restart."""
    allocator, _store, entry = await _seeded(hass, tmp_path, _verified("km-front"))
    _keymaster(hass, "km-front", "Front Door", "Front Door")
    _keymaster(hass, "km-back", "Back Door", "Back Door")
    _keymaster(hass, "km-side", "Side Door", "Side Door")
    target = LockLinkTarget(AssociationMode.VERIFIED, "km-back", "Back Door")
    moved = await async_commit_lock_link_transition(
        allocator, E, _verified("km-front"), target, LockLinkKind.SWITCH
    )
    assert moved.committed and moved.transaction is not None
    hass.config_entries.async_update_entry(
        entry, data=moved.transaction.changes[0].new.merge_into_config(entry.data)
    )
    object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
    async_delete_issue(hass, DOMAIN, barrier_issue_id(E, "km-back"))

    restarted = await _restart(hass, tmp_path, monkeypatch)
    hass.data[DOMAIN][ALLOCATOR] = restarted
    return restarted


def _barrier_issues(hass: Any) -> dict[str, Any]:
    """Return the open adoption barrier Repairs by ID."""
    return {
        issue_id: issue
        for (domain, issue_id), issue in async_get_issue_registry(hass).issues.items()
        if domain == DOMAIN and issue_id.startswith(ADOPTION_BARRIER_ISSUE_PREFIX)
    }


async def _open_barrier_fix(hass: Any) -> dict[str, Any]:
    """Open the Fix flow of the entry's Back Door barrier Repair."""
    assert await async_setup_component(hass, "repairs", {})
    hass.config.components.add(DOMAIN)
    result: dict[str, Any] = await hass.data["repairs"]["flow_manager"].async_init(
        DOMAIN, context={"issue_id": barrier_issue_id(E, "km-back")}
    )
    return result


async def test_restored_barrier_of_a_disabled_entry_raises_a_repair(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart names the disabled entry and the lock pausing all codes."""
    restarted = await _barrier_repair(hass, tmp_path, monkeypatch)

    assert restarted._readoption_barriers == {E: "km-back"}
    issue = _barrier_issues(hass)[barrier_issue_id(E, "km-back")]
    assert issue.is_fixable and issue.translation_key == "adoption_barrier"
    assert issue.translation_placeholders == {
        "entry_name": hass.config_entries.async_get_entry(E).title,
        "lock_name": "Back Door",
    }

    await _read_lock(restarted, monkeypatch, "km-back", {})

    assert restarted._readoption_barriers == {}
    assert _barrier_issues(hass) == {}


@pytest.mark.parametrize(
    ("choice", "barrier"),
    [(ASSOCIATION_CHOICE_LOCKLESS, None), ("km-side", "km-side")],
)
async def test_barrier_fix_moves_or_lifts_the_pause(
    hass: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
    barrier: str | None,
) -> None:
    """Calendar only lifts the barrier; another lock takes it over."""
    restarted = await _barrier_repair(hass, tmp_path, monkeypatch)
    result = await _open_barrier_fix(hass)
    names, default, _options = _field(result)
    assert names == [CONF_ASSOCIATION_ENTRY_CHOICE] and default == "km-back"
    assert result["description_placeholders"]["lock_name"] == "Back Door"

    unchanged = await _submit(hass, result["flow_id"], "km-back")
    assert unchanged["type"] is FlowResultType.ABORT
    assert unchanged["reason"] == "lock_unchanged"
    result = await _open_barrier_fix(hass)
    result = await _submit(hass, result["flow_id"], choice)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    if barrier is None:
        assert restarted._readoption_barriers == {}
        assert _barrier_issues(hass) == {}
        return
    assert restarted._readoption_barriers == {E: barrier}
    assert set(_barrier_issues(hass)) == {barrier_issue_id(E, barrier)}


async def test_removing_the_entry_clears_its_barrier_repair(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removed entry holds no barrier, so its Repair closes."""
    restarted = await _barrier_repair(hass, tmp_path, monkeypatch)
    assert _barrier_issues(hass)

    await restarted.async_mark_entry_removed(E)

    assert restarted._readoption_barriers == {}
    assert _barrier_issues(hass) == {}


async def test_barrier_repair_of_a_disabled_entry_is_listed(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hass_ws_client: Any
) -> None:
    """Home Assistant hides a disabled entry's Repairs, so none is bound to it."""
    await _barrier_repair(hass, tmp_path, monkeypatch)
    issue = _barrier_issues(hass)[barrier_issue_id(E, "km-back")]
    assert issue.data == {"entry_id": E, "lock_key": "km-back"}
    assert not async_get_issue_registry(hass).async_is_hidden(issue)

    assert await async_setup_component(hass, "repairs", {})
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "repairs/list_issues"})
    listed = (await client.receive_json())["result"]["issues"]

    assert barrier_issue_id(E, "km-back") in {issue["issue_id"] for issue in listed}


async def test_removing_an_entry_dismisses_its_barrier_repair(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a bound config entry, removal closes the Repair itself."""
    await _barrier_repair(hass, tmp_path, monkeypatch)
    assert _barrier_issues(hass)

    dismiss_barrier_repairs(hass, E)

    assert _barrier_issues(hass) == {}
