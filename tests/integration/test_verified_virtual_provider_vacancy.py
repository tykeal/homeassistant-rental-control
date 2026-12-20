# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Real Keymaster virtual-slot providers confirm vacancy only on full reads.

Akuvox and Schlage store Keymaster slots as tagged device users. Since
Keymaster v0.8.0 (FutureTense/keymaster#874) a complete read reports every
managed slot, so a vacant slot arrives with ``in_use=False``, while an
incomplete read raises ``UsercodeReadError`` and the coordinator marks the
lock's occupancy unconfirmed. These tests drive the packaged providers of
the baseline and latest releases against fake device services and prove
Rental Control frees a slot only after a confirmed vacant read and holds
issuance again as soon as a read fails.
"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType
from types import SimpleNamespace
from typing import Any

from homeassistant.core import ServiceCall
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.keymaster_releases import KEYMASTER_TARGETS
from tests.fixtures.keymaster_releases import extract_keymaster_release
from tests.fixtures.keymaster_releases import remove_imported_package
from tests.integration.test_verified_consumer_dispatch import _CODE
from tests.integration.test_verified_consumer_dispatch import _KM_ENTRY_ID
from tests.integration.test_verified_consumer_dispatch import _SLOT
from tests.integration.test_verified_consumer_dispatch import KEYMASTER_TEXT_FIXTURE
from tests.integration.test_verified_native_empty_read import _observe
from tests.integration.test_verified_slot_occupancy import _PIN_KEY
from tests.integration.test_verified_slot_occupancy import _UNCONFIRMED
from tests.integration.test_verified_slot_occupancy import _assert_free
from tests.integration.test_verified_slot_occupancy import _assert_unreadable
from tests.integration.test_verified_slot_occupancy import _occupancy
from tests.integration.test_verified_slot_occupancy import _setup

_PACKAGE = "custom_components.keymaster"
_LOCK_ENTITY_ID = "lock.selected_physical_lock"
_UNCONFIRMED_ATTRIBUTES = {"in_use": None, "pin_unreadable": False}
_VACANT_ATTRIBUTES = {"in_use": False, "pin_unreadable": False}
_RELEASES = KEYMASTER_TARGETS


class _FakeDevice:
    """Fake Akuvox or Schlage device services holding tagged user records."""

    def __init__(self, hass, platform: str) -> None:
        """Register the device's read and delete services."""
        self.platform = platform
        self.records: dict[str, str] = {}
        self.fail_reads = False
        if platform == "akuvox":
            domain, read, delete = "local_akuvox", "list_users", "delete_user"
        else:
            domain, read, delete = "schlage", "get_codes", "delete_code"
        hass.services.async_register(
            domain, read, self._read, supports_response=SupportsResponse.ONLY
        )
        hass.services.async_register(domain, delete, self._delete)

    def add(self, slot: int, code: str) -> None:
        """Store a Keymaster-tagged user for ``slot``."""
        self.records[f"user-{slot}"] = code

    def _read(self, call: ServiceCall) -> dict[str, Any]:
        """Return the stored records in the platform's response schema."""
        if self.fail_reads:
            raise HomeAssistantError("device unreachable")
        if self.platform == "akuvox":
            users = [
                {
                    "id": user_id,
                    "user_id": user_id,
                    "name": f"[KM:{_SLOT}] Guest",
                    "private_pin": code,
                    "source_type": "1",
                }
                for user_id, code in self.records.items()
            ]
            return {_LOCK_ENTITY_ID: {"users": users}}
        return {
            _LOCK_ENTITY_ID: {
                code_id: {"name": f"[KM:{_SLOT}] Guest", "code": code}
                for code_id, code in self.records.items()
            }
        }

    def _delete(self, call: ServiceCall) -> None:
        """Delete the record addressed by the provider."""
        if self.platform == "akuvox":
            self.records.pop(call.data["id"])
            return
        assert call.data["name"] == f"[KM:{_SLOT}] Guest"
        self.records.clear()


def _packaged_provider_class(tmp_path: Path, release: str, platform: str) -> Any:
    """Load a provider class from one verified packaged release."""
    package_root = extract_keymaster_release(release, tmp_path / "provider-src")
    assert not any(
        name == _PACKAGE or name.startswith(f"{_PACKAGE}.") for name in sys.modules
    )
    package = ModuleType(_PACKAGE)
    package.__dict__["__path__"] = [str(package_root)]
    providers = ModuleType(f"{_PACKAGE}.providers")
    providers.__dict__["__path__"] = [str(package_root / "providers")]
    sys.modules[_PACKAGE] = package
    sys.modules[providers.__name__] = providers
    try:
        module = import_module(f"{_PACKAGE}.providers.{platform}")
    finally:
        remove_imported_package(_PACKAGE)
    assert module.__file__ is not None
    assert Path(module.__file__).is_relative_to(package_root)
    name = "AkuvoxLockProvider" if platform == "akuvox" else "SchlageLockProvider"
    return getattr(module, name)


async def _install(
    hass, tmp_path: Path, release: str, platform: str
) -> tuple[Any, _FakeDevice, str]:
    """Set up a verified consumer whose Keymaster lock uses a real provider."""
    _coordinator, _store, entity_ids = await _setup(
        hass, tmp_path, release, real_runtime=True
    )
    runtime = hass.data[KEYMASTER_TEXT_FIXTURE]
    provider_class = _packaged_provider_class(tmp_path, release, platform)
    runtime.lock.provider = provider_class(
        hass=hass,
        lock_entity_id=_LOCK_ENTITY_ID,
        keymaster_config_entry=SimpleNamespace(
            entry_id=runtime.lock.keymaster_config_entry_id,
            data={"start_from": _SLOT, "slots": 1},
        ),
        device_registry=dr.async_get(hass),
        entity_registry=er.async_get(hass),
    )
    return runtime, _FakeDevice(hass, platform), entity_ids[_PIN_KEY]


async def _poll(hass, runtime) -> list[tuple[int, bool | None]]:
    """Run one packaged Keymaster usercode poll and publish the result.

    Mirrors the packaged coordinator: an incomplete read is handed to its
    occupancy invalidation, which returns only the slots actually read.
    """
    manager = runtime.manager
    try:
        usercodes: list[Any] = await runtime.lock.provider.async_get_usercodes()
    except Exception as err:
        if type(err).__name__ != "UsercodeReadError":
            raise
        usercodes = manager._invalidate_lock_occupancy(runtime.lock, err)
    await manager._update_code_slots(kmlock=runtime.lock, usercodes=usercodes)
    manager.async_schedule_keymaster_notifications([_KM_ENTRY_ID])
    await hass.async_block_till_done()
    return [(slot.slot_num, slot.in_use) for slot in usercodes]


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("platform", ("akuvox", "schlage"))
@pytest.mark.parametrize("release", _RELEASES)
async def test_complete_empty_read_confirms_vacancy(
    hass, tmp_path: Path, release: str, platform: str
) -> None:
    """A complete read of an empty device frees the slot for issuance."""
    runtime, _device, pin_id = await _install(hass, tmp_path, release, platform)

    for _ in range(3):
        assert await _poll(hass, runtime) == [(_SLOT, False)]

    assert _occupancy(hass, pin_id) == _VACANT_ATTRIBUTES
    await _assert_free(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("platform", ("akuvox", "schlage"))
@pytest.mark.parametrize("release", _RELEASES)
async def test_failed_read_revokes_confirmed_vacancy(
    hass, tmp_path: Path, release: str, platform: str
) -> None:
    """A failed read after a confirmed vacancy holds issuance again."""
    runtime, device, pin_id = await _install(hass, tmp_path, release, platform)
    assert await _poll(hass, runtime) == [(_SLOT, False)]
    await _assert_free(hass)

    device.fail_reads = True
    for _ in range(3):
        assert await _poll(hass, runtime) == []

    assert _occupancy(hass, pin_id) == _UNCONFIRMED_ATTRIBUTES
    await _assert_unreadable(hass, _UNCONFIRMED)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("platform", ("akuvox", "schlage"))
@pytest.mark.parametrize("release", _RELEASES)
async def test_cleared_virtual_slot_frees_only_after_vacant_read(
    hass, tmp_path: Path, release: str, platform: str
) -> None:
    """After a real reset, only a complete vacant read confirms the slot free.

    The packaged reset deletes the device user and clears the slot; its
    refresh is deferred so each poll below is an explicit provider read.
    """
    runtime, device, pin_id = await _install(hass, tmp_path, release, platform)
    device.add(_SLOT, _CODE)

    assert await _poll(hass, runtime) == [(_SLOT, True)]
    assert hass.states.get(pin_id).state == _CODE
    assert _occupancy(hass, pin_id) == {"in_use": True, "pin_unreadable": False}
    _lifecycle, managed_slot, _observation = await _observe(hass)
    assert managed_slot.status is not SlotStatus.FREE

    await runtime.manager.reset_code_slot(_KM_ENTRY_ID, _SLOT, defer_refresh=True)
    await hass.async_block_till_done()
    assert device.records == {}

    device.fail_reads = True
    assert await _poll(hass, runtime) == []
    assert _occupancy(hass, pin_id) == _UNCONFIRMED_ATTRIBUTES
    await _assert_unreadable(hass, _UNCONFIRMED)

    device.fail_reads = False
    assert await _poll(hass, runtime) == [(_SLOT, False)]
    assert hass.states.get(pin_id).state in {"", "unknown"}
    assert _occupancy(hass, pin_id) == _VACANT_ATTRIBUTES
    await _assert_free(hass)
