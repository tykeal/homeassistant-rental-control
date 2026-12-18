# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Diagnostics explain a stalled write without exporting codes or identities."""

from __future__ import annotations

import json
from pathlib import Path

from homeassistant.helpers.json import ExtendedJSONEncoder
import pytest

from custom_components.rental_control.allocator.reissue_holds import (
    forced_release_hold_key,
)
from custom_components.rental_control.allocator.reissue_preview import (
    observe_managed_slots_without_mutation,
)
from custom_components.rental_control.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.rental_control.event_overrides_helpers.set_refusals import (
    report_set_refusal,
)

from tests.integration.test_owner_slot_relocation import _setup
from tests.integration.test_unfenced_owner_relocation import _owner
from tests.integration.test_unfenced_owner_relocation import _prepare
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID

_BOOKING = "booking-guest-c"
_ALIAS = f"previous-guest:observed:{_RC_ENTRY_ID}:{_KM_ENTRY_ID}:16"
_HOLD = forced_release_hold_key("earlier-guest", _RC_ENTRY_ID, _KM_ENTRY_ID, 17)
_CODES = {_BOOKING: "6396", _ALIAS: "8642", _HOLD: "5173"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_slot_rows_report_refusals_fences_and_owner_kinds(
    hass, tmp_path: Path
) -> None:
    """Refusal codes, fence summaries and owner kinds; no secrets."""
    owners = [
        (_CODES[_BOOKING], _owner(_BOOKING, 16)),
        (_CODES[_ALIAS], _owner(_ALIAS, 16, observed=True)),
        (_CODES[_HOLD], _owner(_HOLD, 17)),
    ]
    coordinator, _store, _allocator, lock = await _setup(hass, tmp_path, owners)
    assert await _prepare(hass, _BOOKING, 16) is not None
    lock.pins[16] = _CODES[_ALIAS]
    coordinator._observe_managed_slots = lambda: observe_managed_slots_without_mutation(
        coordinator
    )
    overrides = coordinator.event_overrides
    report_set_refusal(overrides, coordinator, 18, "source_held")
    report_set_refusal(overrides, coordinator, 16, "owner_other_slot", "update_times")

    result = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)

    owner_rows = {
        row["slot"]: row
        for record in result["allocator"]["records"]
        for row in record["owners"]
    }
    booking = next(
        row
        for record in result["allocator"]["records"]
        for row in record["owners"]
        if not row["observed_alias"] and not row["forced_release_hold"]
    )
    assert owner_rows[17]["forced_release_hold"] is True
    assert owner_rows[17]["observed_alias"] is False
    assert sum(row["observed_alias"] for row in owner_rows.values()) == 1
    slots = {row["slot"]: row for row in result["slots"]}
    assert slots[16]["pending_fences"] == [
        {
            "fence_type": "allocation",
            "own_entry": True,
            "owner_identity_key": booking["identity_key"],
        }
    ]
    assert booking["identity_key"].startswith("identity-")
    assert slots[16]["last_update_times_refusal"] == "owner_other_slot"
    assert slots[16]["last_set_refusal"] is None
    assert slots[18]["last_set_refusal"] == "source_held"
    assert slots[18]["pending_fences"] == []
    dump = json.dumps(result, cls=ExtendedJSONEncoder)
    # Tokens are random hex, so codes are checked as whole JSON strings.
    for code in _CODES.values():
        assert f'"{code}"' not in dump
    for identity in (*_CODES, "previous-guest", "earlier-guest"):
        assert identity not in dump


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fences_unknown_while_snapshot_not_current(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store that is not ready reports fences as unknown, not as none."""
    coordinator, store, _allocator, _lock = await _setup(
        hass, tmp_path, [(_CODES[_BOOKING], _owner(_BOOKING, 16))]
    )
    coordinator._observe_managed_slots = lambda: observe_managed_slots_without_mutation(
        coordinator
    )
    monkeypatch.setattr(store, "operation_snapshot_ready", lambda: False)

    result = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)

    assert {row["pending_fences"] for row in result["slots"]} == {None}
