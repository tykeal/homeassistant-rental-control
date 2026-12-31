# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Lockless entries publish codes while the shared registry is unverified.

Issue #1005: after upgrading from v4.0.x, an installation whose storage
directory leaves the registry's process lock file unsafe (here a second
hard link, which Rental Control never repairs) never verifies the
protected registry. Activation then leaves it ``unverified`` with
``unsafe_lock`` and marks the registry lost. That state exists to keep
physical lock slots safe, yet it also withheld every lockless entry's
``slot_code`` without a single warning, though such an entry programs
no lock at all.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from aioresponses import aioresponses
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import STORAGE_MANAGER
import homeassistant.util.dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.allocator import issuance
from custom_components.rental_control.allocator import protected_store
from custom_components.rental_control.allocator import singleton
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.models import ProtectionLoadResult
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.registry_files import _IO_LOCK_NAME
from custom_components.rental_control.allocator.singleton import get_allocator
from custom_components.rental_control.allocator.storage_repair import ISSUE_ID
from custom_components.rental_control.const import CONF_ASSOCIATION_GENERATION
from custom_components.rental_control.const import CONF_ASSOCIATION_MODE
from custom_components.rental_control.const import CONF_ASSOCIATION_TRANSACTION_ID
from custom_components.rental_control.const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.const import STORE_CODE_REGISTRY_KEY
from custom_components.rental_control.coordinator_helpers.diagnostics import (
    _association_status_diagnostics,
)
from custom_components.rental_control.coordinator_helpers.diagnostics import (
    _protection_status_diagnostics,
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


@pytest.fixture(autouse=True)
def fresh_create_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test its own allocator creation lock.

    Entries set up together contend for the module-level lock, which
    binds it to this test's event loop; later tests run on another loop.
    """
    monkeypatch.setattr(singleton, "_CREATE_LOCK", asyncio.Lock())


@pytest.fixture
def storage_dir(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Isolate HA storage and leave the registry I/O lock file unsafe.

    A second hard link shares the lock file's inode, which Rental Control
    reports but never repairs, so the registry stays unverified.
    """
    storage = _isolated_storage(hass, tmp_path, monkeypatch)
    lock_file = storage / _IO_LOCK_NAME
    lock_file.touch(mode=0o600)
    os.link(lock_file, tmp_path / "lock-alias")
    return storage


def _isolated_storage(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Point HA's configuration and storage at an empty test directory."""
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    hass.data.pop(STORAGE_MANAGER, None)
    storage = tmp_path / ".storage"
    storage.mkdir(parents=True, exist_ok=True)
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


def _phone_ics(*phones: str) -> str:
    """Build a calendar with one future stay per guest phone number."""
    events = "".join(
        "BEGIN:VEVENT\r\n"
        f"DTSTART:{(FROZEN_TIME + timedelta(days=5 + 10 * index)):%Y%m%d}T160000Z\r\n"
        f"DTEND:{(FROZEN_TIME + timedelta(days=8 + 10 * index)):%Y%m%d}T110000Z\r\n"
        f"UID:stay-{index}@example.com\r\n"
        f"SUMMARY:Reserved: Guest {index}\r\n"
        f"DESCRIPTION:Phone: +1555000{phone}\\nGuests: 2\r\n"
        "STATUS:CONFIRMED\r\n"
        "END:VEVENT\r\n"
        for index, phone in enumerate(phones)
    )
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        f"{events}END:VCALENDAR\r\n"
    )


async def _setup_all(
    hass: HomeAssistant,
    entries: list[MockConfigEntry],
    bodies: dict[str, str] | None = None,
) -> None:
    """Set every entry up against a frozen clock and stubbed calendars."""
    for entry in entries:
        entry.add_to_hass(hass)
    with aioresponses() as mock_session, pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(dt_util, "now", lambda *_args: FROZEN_TIME)
        patcher.setattr(
            dt_util, "start_of_local_day", lambda *_args: FROZEN_START_OF_DAY
        )
        for entry in entries:
            body = (bodies or {}).get(entry.entry_id, future_ics())
            mock_session.get(entry.data["url"], status=200, body=body, repeat=True)
        for entry in entries:
            if entry.state is ConfigEntryState.NOT_LOADED:
                assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _refresh(
    hass: HomeAssistant, entry: MockConfigEntry, body: str | None = None
) -> None:
    """Drive one more coordinator refresh against the same frozen clock."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    with aioresponses() as mock_session, pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(dt_util, "now", lambda *_args: FROZEN_TIME)
        patcher.setattr(
            dt_util, "start_of_local_day", lambda *_args: FROZEN_START_OF_DAY
        )
        mock_session.get(
            entry.data["url"], status=200, body=body or future_ics(), repeat=True
        )
        await coordinator.async_refresh()
        await hass.async_block_till_done()


def _event_attributes(
    hass: HomeAssistant, entry: MockConfigEntry, index: int = 0
) -> dict[str, Any]:
    """Return the attributes the entry's event sensor publishes."""
    registry = er.async_get(hass)
    sensor = next(
        entity
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == "sensor" and entity.entity_id.endswith(f"event_{index}")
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
    bodies = {
        entry.entry_id: _phone_ics(f"{index}111") for index, entry in enumerate(entries)
    }

    await _setup_all(hass, entries, bodies)

    _assert_unverified_registry(hass)
    for index, entry in enumerate(entries):
        assert _event_attributes(hass, entry)["slot_code"] == f"{index}111"
    for index, entry in enumerate(entries):
        await _refresh(hass, entry, bodies[entry.entry_id])
        assert _event_attributes(hass, entry)["slot_code"] == f"{index}111"


async def test_colliding_lockless_codes_stay_unique_and_stable(
    hass: HomeAssistant,
    storage_dir: Path,  # noqa: ARG001
) -> None:
    """Codes that collide stay distinct, and keep their value, across refreshes.

    Two stays in one entry and a stay in another entry all prefer the
    same last four digits. The session allocator resolves the collisions
    once and keeps each binding, so no stay loses its code on the next
    refresh and no two stays share one, though nothing is saved.
    """
    first = _entry("first")
    second = _entry("second")
    bodies = {
        first.entry_id: _phone_ics(_LAST_FOUR, _LAST_FOUR),
        second.entry_id: _phone_ics(_LAST_FOUR),
    }

    await _setup_all(hass, [first, second], bodies)

    _assert_unverified_registry(hass)
    published = [
        _event_attributes(hass, first, 0)["slot_code"],
        _event_attributes(hass, first, 1)["slot_code"],
        _event_attributes(hass, second, 0)["slot_code"],
    ]
    assert all(code is not None for code in published)
    assert len(set(published)) == 3
    assert _LAST_FOUR in published

    for entry in (first, second):
        await _refresh(hass, entry, bodies[entry.entry_id])
    assert [
        _event_attributes(hass, first, 0)["slot_code"],
        _event_attributes(hass, first, 1)["slot_code"],
        _event_attributes(hass, second, 0)["slot_code"],
    ] == published


async def test_removed_lockless_entry_frees_its_session_codes(
    hass: HomeAssistant,
    storage_dir: Path,  # noqa: ARG001
) -> None:
    """Removing an entry releases the codes it held in the session."""
    first = _entry("first")
    await _setup_all(hass, [first])
    _assert_unverified_registry(hass)
    assert _event_attributes(hass, first)["slot_code"] == _LAST_FOUR

    assert await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    second = _entry("second")
    await _setup_all(hass, [second])

    assert _event_attributes(hass, second)["slot_code"] == _LAST_FOUR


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
        # The lock file WARNING names a path that contains this test's name.
        and not record.name.endswith(".storage_repair")
        and lockless.entry_id in record.getMessage()
        and "withh" in record.getMessage()
    ]
    assert len(withheld) == 1


async def test_unsafe_lock_file_names_the_failed_check_once(
    hass: HomeAssistant,
    storage_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The WARNING, Repair and diagnostics name the check, path and fix."""
    entry = _entry("repair")
    lock_path = str(storage_dir / _IO_LOCK_NAME)

    with caplog.at_level(logging.WARNING):
        await _setup_all(hass, [entry])
        await _refresh(hass, entry)

    _assert_unverified_registry(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)
    assert issue is not None
    assert issue.translation_key == f"{ISSUE_ID}_lock_link_count"
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["path"] == lock_path
    assert issue.translation_placeholders["uid"] == str(os.geteuid())
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "cannot use its door code registry lock file" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "lock_link_count" in warnings[0]
    assert lock_path in warnings[0]
    assert f"rm {lock_path}" in warnings[0]
    assert _LAST_FOUR not in caplog.text
    assert _protection_status_diagnostics(hass)["lock_check"] == "lock_link_count"


async def test_lock_file_with_wrong_mode_heals_at_startup(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock file left 0644 by a restore is made private and verifies."""
    storage = _isolated_storage(hass, tmp_path, monkeypatch)
    lock_file = storage / _IO_LOCK_NAME
    lock_file.touch(mode=0o600)
    os.chmod(lock_file, 0o644)
    entry = _entry("healed")

    await _setup_all(hass, [entry])

    store = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE]
    assert store.authorization_state.value == "ready"
    assert lock_file.stat().st_mode & 0o777 == 0o600
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None
    assert "lock_check" not in _protection_status_diagnostics(hass)
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR


_UNUSABLE_LOADS = [
    pytest.param(
        ProtectionLoadState.PROTECTIVE_UNKNOWN, "operation_failed", id="unknown"
    ),
    pytest.param(
        ProtectionLoadState.PROTECTIVE_UNKNOWN, "quarantine_evidence", id="quarantined"
    ),
    pytest.param(
        ProtectionLoadState.PROTECTIVE_UNKNOWN, "partial_history", id="unverifiable"
    ),
    pytest.param(
        ProtectionLoadState.PROTECTIVE_UNKNOWN, "marker_missing", id="missing"
    ),
    pytest.param(
        ProtectionLoadState.PROTECTIVE_UNKNOWN,
        "external_restore_suspected",
        id="restore-suspected",
    ),
    pytest.param(ProtectionLoadState.BUSY, "lock_unavailable", id="busy"),
    pytest.param(ProtectionLoadState.UNAVAILABLE, "unsafe_lock", id="unsafe-lock"),
    pytest.param(None, "protected_load_failed", id="load-failed"),
]


def _fail_registry_load(
    monkeypatch: pytest.MonkeyPatch, state: ProtectionLoadState | None, failure: str
) -> None:
    """Make the protected registry load end in the given unusable state."""

    async def load(
        _lock: Any, _storage_dir: Path, *, on_completion: Any, **_kwargs: Any
    ) -> ProtectionLoadResult:
        """Report the chosen outcome exactly as the real recovery does."""
        if state is None:
            raise OSError("load failed")
        result = ProtectionLoadResult(state, failure_code=failure)
        on_completion(result)
        return result

    monkeypatch.setattr(protected_store, "async_recover_protection_files", load)


def _locked_cycle(entry_id: str) -> CycleRequest:
    """Build a lock-backed cycle asking for one new code."""
    return CycleRequest(
        observation=CycleObservation(
            entry_id=entry_id,
            lockname="front_door",
            managed_slots=frozenset({10}),
            observed_codes={},
            unreadable_slots=frozenset(),
        ),
        adoptions=[],
        rekeys=[],
        allocations=[
            AllocationRequest(
                entry_id=entry_id,
                identity_key="locked-stay",
                preferred_code="2468",
                code_length=4,
                lockname="front_door",
                slot=10,
            )
        ],
        active_keys={"locked-stay"},
    )


@pytest.mark.parametrize("explicit", [False, True], ids=["legacy", "explicit"])
@pytest.mark.parametrize(("state", "failure"), _UNUSABLE_LOADS)
async def test_lockless_entry_publishes_under_every_unusable_registry_state(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: ProtectionLoadState | None,
    failure: str,
    explicit: bool,
) -> None:
    """No registry state withholds a lockless code; a lock stays gated (#1005).

    The storage directory holds no registry files at all, as on the
    reporter's installation, and none are written. An entry that chose
    "no lock" explicitly publishes as well, though the registry cannot
    confirm that choice.
    """
    storage = _isolated_storage(hass, tmp_path, monkeypatch)
    _fail_registry_load(monkeypatch, state, failure)
    entry = _entry("lockless")
    if explicit:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=entry.title,
            version=entry.version,
            minor_version=entry.minor_version,
            unique_id=entry.unique_id,
            entry_id=entry.entry_id,
            data={
                **entry.data,
                CONF_ASSOCIATION_MODE: "explicit_lockless",
                CONF_ASSOCIATION_GENERATION: 1,
                CONF_ASSOCIATION_TRANSACTION_ID: "a" * 32,
                CONF_VERIFIED_KEYMASTER_ENTRY_ID: None,
            },
        )

    await _setup_all(hass, [entry])

    store = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE]
    assert store.authorization_state.value != "ready"
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR
    await _refresh(hass, entry)
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR
    assert not list(storage.glob("rental_control.code_registry*"))

    allocator = get_allocator(hass)
    assert allocator is not None
    assert not allocator._registry.records
    locked = await allocator.async_resolve_cycle(_locked_cycle("locked"))
    assert locked.blocked_reason == "protective_unknown"
    assert locked.allocated["locked-stay"].code is None


async def test_lockless_entry_keeps_publishing_after_registry_turns_unknown(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry that fails after it was verified still lets codes publish."""
    _isolated_storage(hass, tmp_path, monkeypatch)
    entry = _entry("runtime")
    await _setup_all(hass, [entry], {entry.entry_id: _phone_ics(_LAST_FOUR)})
    store = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE]
    assert store.authorization_state.value == "ready"
    assert _event_attributes(hass, entry)["slot_code"] == _LAST_FOUR

    store.mark_external_restore_suspected()
    await _refresh(hass, entry, _phone_ics(_LAST_FOUR, "1357"))

    assert store.authorization_state.value == "protective_unknown"
    assert _event_attributes(hass, entry, 0)["slot_code"] == _LAST_FOUR
    assert _event_attributes(hass, entry, 1)["slot_code"] == "1357"


async def test_lockless_code_survives_the_commit_that_turns_registry_unknown(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refresh whose commit latches the safety gate still publishes."""
    _isolated_storage(hass, tmp_path, monkeypatch)
    entry = _entry("commit")
    await _setup_all(hass, [entry], {entry.entry_id: _phone_ics(_LAST_FOUR)})
    store = hass.data[DOMAIN][PROTECTED_REGISTRY_STORE]
    assert store.authorization_state.value == "ready"

    async def fail_commit(*_args: Any, **_kwargs: Any) -> ProtectionLoadResult:
        """Latch protective unknown as a failed envelope write would."""
        store.mark_external_restore_suspected()
        return ProtectionLoadResult(
            ProtectionLoadState.PROTECTIVE_UNKNOWN,
            failure_code="envelope_write_failed",
        )

    monkeypatch.setattr(issuance, "async_commit_staged_registry", fail_commit)
    await _refresh(hass, entry, _phone_ics(_LAST_FOUR, "1357"))

    assert store.authorization_state.value == "protective_unknown"
    assert _event_attributes(hass, entry, 0)["slot_code"] == _LAST_FOUR
    assert _event_attributes(hass, entry, 1)["slot_code"] == "1357"
