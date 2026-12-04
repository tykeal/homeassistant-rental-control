# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Lockless entries publish codes while the shared registry is unverified.

Issue #1005: after upgrading from v4.0.x, an installation whose storage
directory leaves the registry's process lock file looking unsafe (for
example a mount that reports every file as ``0644``) never verifies the
protected registry. Activation then leaves it ``unverified`` with
``unsafe_lock`` and marks the registry lost. That state exists to keep
physical lock slots safe, yet it also withheld every lockless entry's
``slot_code`` without a single warning, though such an entry programs
no lock at all.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from aioresponses import aioresponses
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import STORAGE_MANAGER
import homeassistant.util.dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator.registry_files import _IO_LOCK_NAME
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import STORE_CODE_REGISTRY_KEY
from custom_components.rental_control.coordinator_helpers.diagnostics import (
    _association_status_diagnostics,
)

from tests.fixtures.keymaster_releases import artifact_paths
from tests.fixtures.keymaster_releases import extract_legacy_rental_control
from tests.fixtures.keymaster_releases import import_legacy_registry_store
from tests.fixtures.keymaster_releases import remove_imported_package
from tests.integration.helpers import FROZEN_START_OF_DAY
from tests.integration.helpers import FROZEN_TIME
from tests.integration.helpers import future_ics

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_URL = "https://example.com/{}.ics"
_LEGACY_MODULE = "rental_control_v403_lockless_1005"
# ``future_ics`` books a guest whose phone number ends in these digits.
_LAST_FOUR = "7890"


@pytest.fixture
def storage_dir(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Isolate HA storage and leave the registry I/O lock file unsafe.

    The lock file exists but is not private, which is what a storage
    mount that does not keep POSIX modes presents to Rental Control.
    """
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    hass.data.pop(STORAGE_MANAGER, None)
    storage = tmp_path / ".storage"
    storage.mkdir(parents=True, exist_ok=True)
    lock_file = storage / _IO_LOCK_NAME
    lock_file.touch()
    os.chmod(lock_file, 0o644)
    return storage


@pytest.fixture
def legacy_store(
    hass: HomeAssistant,
    tmp_path: Path,
    storage_dir: Path,  # noqa: ARG001
) -> Iterator[Any]:
    """Load the real v4.0.3 registry Store wrapper from the pinned artifact."""
    artifact_paths()
    source = extract_legacy_rental_control(tmp_path / "legacy")
    module = import_legacy_registry_store(source, _LEGACY_MODULE)
    try:
        yield module
    finally:
        remove_imported_package(_LEGACY_MODULE)


def _entry(
    entry_id: str, *, version: int = 11, minor_version: int = 1
) -> MockConfigEntry:
    """Build a last-four entry shaped like the report's diagnostics."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"Rental {entry_id}",
        version=version,
        minor_version=minor_version,
        unique_id=f"lockless-1005-{entry_id}",
        entry_id=entry_id,
        data={
            "name": f"Rental {entry_id}",
            "url": _URL.format(entry_id),
            "timezone": "UTC",
            "checkin": "15:00",
            "checkout": "12:00",
            "days": 180,
            "refresh_frequency": 10,
            "code_length": 4,
            "code_generation": "last_four",
            "start_slot": 10,
            "max_events": 10,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
            "should_update_code": False,
            "honor_event_times": False,
            "ignore_non_reserved": True,
            "trim_names": False,
            "max_name_length": 16,
            "verify_ssl": True,
            "event_prefix": "",
        },
    )


async def _setup_all(hass: HomeAssistant, entries: list[MockConfigEntry]) -> None:
    """Set every entry up against a frozen clock and stubbed calendars."""
    for entry in entries:
        entry.add_to_hass(hass)
    with aioresponses() as mock_session, pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(dt_util, "now", lambda *_args: FROZEN_TIME)
        patcher.setattr(
            dt_util, "start_of_local_day", lambda *_args: FROZEN_START_OF_DAY
        )
        for entry in entries:
            mock_session.get(
                entry.data["url"], status=200, body=future_ics(), repeat=True
            )
        for entry in entries:
            if entry.state is ConfigEntryState.NOT_LOADED:
                assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Drive one more coordinator refresh against the same frozen clock."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    with aioresponses() as mock_session, pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(dt_util, "now", lambda *_args: FROZEN_TIME)
        patcher.setattr(
            dt_util, "start_of_local_day", lambda *_args: FROZEN_START_OF_DAY
        )
        mock_session.get(entry.data["url"], status=200, body=future_ics(), repeat=True)
        await coordinator.async_refresh()
        await hass.async_block_till_done()


def _event_attributes(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Return the attributes the entry's event_0 sensor publishes."""
    registry = er.async_get(hass)
    sensor = next(
        entity
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == "sensor" and entity.entity_id.endswith("event_0")
    )
    state = hass.states.get(sensor.entity_id)
    assert state is not None
    return dict(state.attributes)


def _assert_unverified_registry(hass: HomeAssistant) -> None:
    """Confirm the report's allocator and protection state was reproduced."""
    allocator = get_allocator(hass)
    assert allocator is not None
    store = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE]
    assert store.authorization_state.value == "unverified"
    assert store.last_result.failure_code == "unsafe_lock"
    diagnostics = allocator.diagnostics
    assert diagnostics["registry_lost"] is True
    assert diagnostics["registry_missing"] is False
    assert diagnostics["gate_deadline"] == 0.0
    assert "keymaster" not in hass.config.components


async def _write_v403_registry(hass: HomeAssistant, legacy_store: Any) -> None:
    """Persist a registry exactly as the real v4.0.3 Store wrapper does."""
    registry_module = __import__(
        f"{_LEGACY_MODULE}.allocator.registry", fromlist=["AllocationRegistry"]
    )
    store = legacy_store.RegistryStore(hass)
    payload = store._payload_from_registry(
        registry_module.AllocationRegistry(code_ref_salt="v403salt")
    )
    envelope = {
        "version": store._store.version,
        "minor_version": store._store.minor_version,
        "key": store._store.key,
        "data": payload,
    }
    path = Path(hass.config.path(".storage", STORE_CODE_REGISTRY_KEY))
    path.write_text(json.dumps(envelope))
    assert path.is_file()


async def test_upgraded_lockless_entry_publishes_last_four_code(
    hass: HomeAssistant,
    legacy_store: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An entry upgraded from v4.0.3 keeps publishing its stay's code."""
    await _write_v403_registry(hass, legacy_store)
    entry = _entry("upgraded", version=10, minor_version=1)

    with caplog.at_level(logging.WARNING):
        await _setup_all(hass, [entry])

    _assert_unverified_registry(hass)
    assert entry.version == 11
    attributes = _event_attributes(hass, entry)
    assert attributes["slot_code"] == _LAST_FOUR
    assert attributes["slot_number"] is None

    await _refresh(hass, entry)
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR
    unverified = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "could not be verified" in record.getMessage()
    ]
    assert unverified
    assert sum(entry.entry_id in record.getMessage() for record in unverified) == 1


async def test_fresh_lockless_entry_publishes_last_four_code(
    hass: HomeAssistant,
    storage_dir: Path,  # noqa: ARG001
) -> None:
    """A brand-new lockless entry publishes its code on the same storage."""
    entry = _entry("fresh")

    await _setup_all(hass, [entry])

    _assert_unverified_registry(hass)
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR
    association = _association_status_diagnostics(hass, entry)
    assert association["next_step"] != "select_keymaster_entry"


async def test_three_lockless_entries_all_publish_codes(
    hass: HomeAssistant,
    legacy_store: Any,
) -> None:
    """Every lockless entry publishes, as in the reporter's installation."""
    await _write_v403_registry(hass, legacy_store)
    entries = [_entry(f"entry{index}", version=10) for index in range(3)]

    await _setup_all(hass, entries)

    _assert_unverified_registry(hass)
    for entry in entries:
        assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR
    for entry in entries:
        await _refresh(hass, entry)
        assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR


async def test_lockless_code_still_withheld_beside_an_unread_lock(
    hass: HomeAssistant,
    storage_dir: Path,  # noqa: ARG001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lock-backed entry keeps the unverified registry's gate closed.

    The lock cannot be read while the registry is unverified, so the
    codes programmed into it are unknown and a lockless code could match
    one; the lockless entry is withheld, and says why once.
    """
    locked = _entry("locked")
    locked.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        locked, data={**locked.data, "keymaster_entry_id": "Front Door"}
    )
    lockless = _entry("lockless")

    with caplog.at_level(logging.WARNING):
        await _setup_all(hass, [lockless])
        await _refresh(hass, lockless)

    assert _event_attributes(hass, lockless).get("slot_code") is None
    withheld = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and lockless.entry_id in record.getMessage()
        and "withh" in record.getMessage()
    ]
    assert len(withheld) == 1
