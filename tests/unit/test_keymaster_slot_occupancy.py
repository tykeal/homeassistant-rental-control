# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Classify Keymaster 0.7+ published slot occupancy attributes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from typing import cast

from homeassistant.core import State
import pytest

from custom_components.rental_control import keymaster_slot_occupancy
from custom_components.rental_control.keymaster_identity import CapabilityStatus
from custom_components.rental_control.keymaster_identity import (
    build_capability_identity,
)
from custom_components.rental_control.keymaster_slot_occupancy import (
    empty_slot_value_hidden_status,
)
from custom_components.rental_control.keymaster_slot_occupancy import (
    published_occupancy_status,
)

_MASKED = CapabilityStatus.MASKED.value
_UNCONFIRMED = CapabilityStatus.OCCUPANCY_UNCONFIRMED.value


@pytest.mark.parametrize(
    ("attributes", "expected"),
    (
        pytest.param({}, None, id="legacy-keymaster"),
        pytest.param({"in_use": False, "pin_unreadable": False}, None, id="empty"),
        pytest.param(
            {"in_use": None, "pin_unreadable": False}, _UNCONFIRMED, id="unsynced"
        ),
        pytest.param({"in_use": True, "pin_unreadable": False}, _MASKED, id="in-use"),
        pytest.param(
            {"in_use": False, "pin_unreadable": True}, _MASKED, id="unreadable"
        ),
        pytest.param(
            {"in_use": None, "pin_unreadable": True}, _MASKED, id="unsynced-unreadable"
        ),
        pytest.param({"in_use": False}, _UNCONFIRMED, id="only-in-use"),
        pytest.param({"pin_unreadable": False}, _UNCONFIRMED, id="only-unreadable"),
        pytest.param(
            {"in_use": "false", "pin_unreadable": False}, _UNCONFIRMED, id="text-in-use"
        ),
        pytest.param(
            {"in_use": 0, "pin_unreadable": False}, _UNCONFIRMED, id="int-in-use"
        ),
        pytest.param(
            {"in_use": False, "pin_unreadable": None},
            _UNCONFIRMED,
            id="none-unreadable",
        ),
    ),
)
def test_published_occupancy_status(
    attributes: dict[str, Any], expected: str | None
) -> None:
    """Only a confirmed empty slot or legacy Keymaster reads as empty."""
    assert published_occupancy_status(attributes) == expected


@pytest.mark.parametrize(
    ("property_key", "masked_slots", "expected"),
    (
        pytest.param("text.code_slots:5.pin", set(), _UNCONFIRMED, id="pin"),
        pytest.param("text.code_slots:5.name", set(), None, id="name-ignores-public"),
        pytest.param(
            "datetime.code_slots:5.accesslimit_date_range_start",
            set(),
            None,
            id="date-ignores-public",
        ),
        pytest.param("text.code_slots:5.name", {5}, _MASKED, id="name-private-mask"),
        pytest.param(
            "text.code_slots:6.pin", {5}, _UNCONFIRMED, id="other-slot-masked"
        ),
    ),
)
def test_hidden_status_scopes_public_attributes_to_the_pin(
    monkeypatch: pytest.MonkeyPatch,
    property_key: str,
    masked_slots: set[int],
    expected: str | None,
) -> None:
    """Published occupancy gates the PIN; the private set gates any value."""
    identity = build_capability_identity("km-entry", property_key, generation=1)
    assert identity is not None
    monkeypatch.setattr(
        keymaster_slot_occupancy,
        "slot_is_masked",
        lambda _hass, entry_id, slot: entry_id == "km-entry" and slot in masked_slots,
    )
    state = State("text.any", "unknown", {"in_use": None, "pin_unreadable": False})

    assert (
        empty_slot_value_hidden_status(
            cast(Any, SimpleNamespace()), "km-entry", identity, state
        )
        == expected
    )
