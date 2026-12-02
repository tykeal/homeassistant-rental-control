# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Keymaster 0.7+ slot occupancy attributes gate empty verified reads."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from custom_components.rental_control import util
from custom_components.rental_control.coordinator_helpers import adoption_gate
from custom_components.rental_control.keymaster_identity import CapabilityStatus
from custom_components.rental_control.keymaster_lifecycle import get_keymaster_lifecycle
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.state_handler_capabilities import (
    fresh_slot_capabilities,
)

from tests.integration.test_verified_consumer_dispatch import _RC_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _RELEASES
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import KEYMASTER_TEXT_FIXTURE
from tests.integration.test_verified_consumer_dispatch import (
    _register_recording_services,
)
from tests.integration.test_verified_consumer_dispatch import _setup_verified_consumer
from tests.integration.test_verified_native_empty_read import _DATE_KEYS
from tests.integration.test_verified_native_empty_read import _TEXT_KEYS
from tests.integration.test_verified_native_empty_read import _immediate_sleep
from tests.integration.test_verified_native_empty_read import _install_real_kmlock
from tests.integration.test_verified_native_empty_read import _observe
from tests.integration.test_verified_native_empty_read import _reservation

_V070 = "v0.7.0"
_PIN_KEY = _TEXT_KEYS[1]


def _lifecycle(hass) -> Any:
    """Return the consumer's verified Keymaster lifecycle."""
    lifecycle = get_keymaster_lifecycle(hass, _RC_ENTRY_ID)
    assert lifecycle is not None
    return lifecycle


async def _setup(hass, tmp_path: Path, release: str = _V070) -> tuple[Any, Any, Any]:
    """Create a verified consumer backed by real Keymaster text entities."""
    coordinator, store, entity_ids = await _setup_verified_consumer(
        hass, tmp_path / ".storage", release, native_empty_text=True
    )
    for property_key in _DATE_KEYS:
        hass.states.async_set(entity_ids[property_key], "unknown")
    await hass.async_block_till_done()
    return coordinator, store, entity_ids


async def _keymaster_sync(
    hass, *, pin: str | None = None, in_use: object = False, unreadable=False
) -> None:
    """Publish a Keymaster slot update through the real text entities."""
    fixture = hass.data[KEYMASTER_TEXT_FIXTURE]
    slot = fixture.lock.code_slots[_SLOT]
    slot.pin = pin
    slot.lock_in_use = in_use
    slot.pin_unreadable = unreadable
    fixture.coordinator.async_set_updated_data({})
    await hass.async_block_till_done()


async def _assert_unconfirmed(hass) -> None:
    """Assert the managed slot is unreadable and blocks issuance."""
    lifecycle, managed_slot, observation = await _observe(hass)
    assert managed_slot.status is SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset({_SLOT})
    assert not adoption_gate.evaluate(observation, [], [managed_slot]).complete
    pin = lifecycle.current.get(_PIN_KEY)
    assert pin is None or not pin.ready


async def _assert_free(hass) -> None:
    """Assert the managed slot reads as free and allows issuance."""
    _lifecycle, managed_slot, observation = await _observe(hass)
    assert managed_slot.status is SlotStatus.FREE
    assert observation.unreadable_slots == frozenset()
    assert adoption_gate.evaluate(observation, [], [managed_slot]).complete


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("empty_pin", ("", None))
async def test_unsynced_empty_slot_waits_for_keymaster_sync(
    hass, tmp_path: Path, empty_pin: str | None
) -> None:
    """``in_use`` stays unconfirmed until a sync reports the slot empty."""
    await _setup(hass, tmp_path)
    await _keymaster_sync(hass, pin=empty_pin, in_use=None)
    state = hass.states.get(_lifecycle(hass).current[_PIN_KEY].entity_id)
    assert state.state == ("" if empty_pin == "" else "unknown")
    assert state.attributes["in_use"] is None

    await _assert_unconfirmed(hass)

    await _keymaster_sync(hass, pin=empty_pin, in_use=False)

    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("empty_pin", ("", None))
@pytest.mark.parametrize(
    ("in_use", "unreadable"),
    (
        pytest.param(True, False, id="in-use"),
        pytest.param(True, True, id="in-use-unreadable"),
        pytest.param(False, True, id="inconsistent-unreadable"),
        pytest.param(None, True, id="unsynced-unreadable"),
        pytest.param("yes", False, id="invalid-in-use"),
        pytest.param(False, None, id="invalid-unreadable"),
    ),
)
async def test_occupied_empty_looking_slot_is_never_written(
    hass,
    tmp_path: Path,
    empty_pin: str | None,
    in_use: object,
    unreadable: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published occupancy blocks reads and writes without a private mask."""
    coordinator, store, entity_ids = await _setup(hass, tmp_path)
    kmlock = _install_real_kmlock(hass, tmp_path / "km", _V070)
    await _keymaster_sync(hass, pin=empty_pin, in_use=in_use, unreadable=unreadable)
    assert kmlock.masked_code_slots == set()

    await _assert_unconfirmed(hass)

    events: list[dict[str, Any]] = []
    await _register_recording_services(hass, store, entity_ids, events)
    original_deps = util._keymaster_deps
    monkeypatch.setattr(
        util,
        "_keymaster_deps",
        lambda: replace(original_deps(), sleep=_immediate_sleep),
    )
    result = await coordinator.event_overrides._apply_set(
        coordinator, _SLOT, _reservation(), f"occupied-{in_use}-{unreadable}"
    )

    assert not result.confirmed
    assert events == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_private_mask_overrides_stale_published_free(
    hass, tmp_path: Path
) -> None:
    """A newly masked slot is not freed by a stale ``in_use: false``."""
    await _setup(hass, tmp_path)
    kmlock = _install_real_kmlock(hass, tmp_path / "km", _V070)
    await _assert_free(hass)

    kmlock.masked_code_slots.add(_SLOT)

    await _assert_unconfirmed(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_clear_stays_unconfirmed_until_next_sync(hass, tmp_path: Path) -> None:
    """Keymaster resets ``in_use`` on clear, so the slot waits for a sync."""
    await _setup(hass, tmp_path)
    await _keymaster_sync(hass, pin="2718", in_use=True)
    lifecycle, managed_slot, _observation = await _observe(hass)
    assert managed_slot.status is not SlotStatus.FREE
    assert lifecycle.current[_PIN_KEY].ready

    await _keymaster_sync(hass, pin=None, in_use=None)
    await _assert_unconfirmed(hass)

    await _keymaster_sync(hass, pin=None, in_use=False)
    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_readable_pin_ignores_unconfirmed_occupancy(hass, tmp_path: Path) -> None:
    """A PIN with a value is read normally before the first sync."""
    await _setup(hass, tmp_path)

    await _keymaster_sync(hass, pin="2718", in_use=None)

    lifecycle, managed_slot, observation = await _observe(hass)
    assert lifecycle.current[_PIN_KEY].status is CapabilityStatus.READY
    assert lifecycle.current[_TEXT_KEYS[0]].ready or (
        lifecycle.current[_TEXT_KEYS[0]].status is CapabilityStatus.UNKNOWN_STATE
    )
    assert managed_slot.status is not SlotStatus.UNKNOWN
    assert observation.unreadable_slots == frozenset()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("in_use", (None, True))
async def test_cached_feedback_rechecks_published_occupancy(
    hass, tmp_path: Path, in_use: bool | None
) -> None:
    """Attribute-only occupancy changes drop cached empty PIN feedback."""
    await _setup(hass, tmp_path)
    lifecycle = _lifecycle(hass)
    cached = dict(lifecycle.current)
    assert _PIN_KEY in fresh_slot_capabilities(hass, cached, _SLOT)
    pin_state = hass.states.get(cached[_PIN_KEY].entity_id)

    await _keymaster_sync(hass, pin=None, in_use=in_use)

    assert hass.states.get(cached[_PIN_KEY].entity_id).state == pin_state.state
    assert _PIN_KEY not in fresh_slot_capabilities(hass, cached, _SLOT)
    assert _TEXT_KEYS[0] in fresh_slot_capabilities(hass, cached, _SLOT)
    current = _lifecycle(hass).current.get(_PIN_KEY)
    assert current is None or not current.ready


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("release", _RELEASES)
async def test_occupancy_attributes_follow_the_keymaster_release(
    hass, tmp_path: Path, release: str
) -> None:
    """Older Keymaster publishes no occupancy and keeps empty slots free."""
    await _setup(hass, tmp_path, release)
    attributes = hass.states.get(
        _lifecycle(hass).current[_PIN_KEY].entity_id
    ).attributes

    assert ("in_use" in attributes) is (release == _V070)
    assert ("pin_unreadable" in attributes) is (release == _V070)
    await _assert_free(hass)
