# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Integration coverage for allocator adoption behaviour."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime
from datetime import timedelta
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from types import SimpleNamespace
from typing import Any
from typing import cast

from homeassistant.util import dt as dt_util
import pytest

from custom_components.rental_control.allocator import allocator as allocator_module
from custom_components.rental_control.allocator import conflict_notices
from custom_components.rental_control.allocator import registry_commit
from custom_components.rental_control.allocator import registry_mutation
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.association_references import (
    ledger_allocation_references,
)
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.registry import AllocationRegistry
from custom_components.rental_control.allocator.registry import physical_slots
from custom_components.rental_control.allocator.registry_commit import (
    async_commit_protection_transaction,
)
from custom_components.rental_control.allocator.registry_safety_models import (
    PendingSlotFence,
)
from custom_components.rental_control.allocator.store import code_ref_for
from custom_components.rental_control.allocator.store import serialize_registry_ledger
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import PROTECTED_REGISTRY_STORE
from custom_components.rental_control.coordinator_helpers import code_allocation
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.fake_hass import fake_config


@pytest.fixture
def notifications(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture persistent notifications raised by allocator adoption."""
    captured: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: captured.append(message),
    )
    return captured


async def test_empty_registry_adopts_coded_slots_without_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty registry adopts observed codes and leaves them unchanged."""
    allocator = _allocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    first = _reservation("identity-a", "Alpha Guest", "9999")
    second = _reservation("identity-b", "Beta Guest", "8888", days_offset=5)
    slots = [
        _slot(1, "1357", "RC Alpha Guest"),
        _slot(2, "2468", "RC Beta Guest", days_offset=5),
    ]

    await code_allocation.async_resolve_codes(
        _fake_hass(),
        "entry-a",
        "front",
        4,
        slots,
        [first, second],
    )

    assert first.slot_code == "1357"
    assert second.slot_code == "2468"
    assert allocator._registry.code_for_identity("identity-a") == "1357"
    assert allocator._registry.code_for_identity("identity-b") == "2468"
    assert [slot.actual_code for slot in slots] == ["1357", "2468"]


async def test_duplicate_adoption_records_conflict_without_rotation(
    notifications: list[str],
) -> None:
    """A live duplicate is reported and neither owner is rotated."""
    allocator = _allocator()

    first = await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1357",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    second = await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-b",
            identity_key="identity-b",
            code="1357",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )

    record = allocator._registry.records["1357"]
    assert first.code == second.code == "1357"
    assert {(owner.identity_key, owner.slot) for owner in record.owners} == {
        ("identity-a", 1),
        ("identity-b", 2),
    }
    assert notifications
    assert "code_ref" in notifications[0]
    assert "1357" not in notifications[0]
    assert not allocator._registry.is_available("1357", 4, "identity-c")


async def test_duplicate_adoption_is_idempotent(
    notifications: list[str],
) -> None:
    """Repeating duplicate observations records no extra owners or reports."""
    allocator = _allocator()
    duplicate = AdoptionRequest(
        entry_id="entry-b",
        identity_key="identity-b",
        code="1357",
        code_length=4,
        lockname="front",
        slot=2,
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1357",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(duplicate)
    await allocator.async_adopt(duplicate)

    assert len(allocator._registry.records["1357"].owners) == 2
    assert len(notifications) == 1


async def _protected_notice_allocator(
    hass: Any, storage: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[DoorCodeAllocator, ProtectedRegistryStore, list[tuple[str, int, bool]]]:
    """Create a real acknowledged store with one physical-only owner."""
    lock = asyncio.Lock()
    registry = AllocationRegistry(code_ref_salt="notice-test-salt")
    owner = AllocationOwner(
        "booking",
        "lockless",
        AllocationOrigin.ADOPTED,
        None,
        None,
        first_seen="now",
        last_seen="now",
    )
    registry.add_owner(
        "4831", 4, owner, code_ref_for("4831", registry.code_ref_salt), "now"
    )
    other = AllocationOwner(
        "physical",
        "guest",
        AllocationOrigin.ADOPTED,
        "front",
        2,
        first_seen="now",
        last_seen="now",
    )
    registry.add_owner(
        "8765", 4, other, code_ref_for("8765", registry.code_ref_salt), "now"
    )
    if kind == "reissued":
        hold = AllocationOwner(
            "other",
            "old:reissued:other:front:2",
            AllocationOrigin.ADOPTED,
            "front",
            2,
            lock_observed=True,
            first_seen="now",
            last_seen="now",
        )
        registry.add_owner(
            "4831", 4, hold, code_ref_for("4831", registry.code_ref_salt), "now"
        )
    envelope = {
        "version": 2,
        "minor_version": 1,
        "key": "rental_control.code_registry",
        "data": {
            "schema_version": 1,
            "transaction_id": "a" * 32,
            "generation": 1,
            "ledger": serialize_registry_ledger(registry),
            "associations": [],
            "attestations": [],
            "pending_fences": [],
            "holds": [],
            "tombstones": [],
            "pending_config": [],
        },
    }
    storage.mkdir(parents=True, exist_ok=True)
    result = await async_commit_protection_transaction(lock, storage, envelope)
    assert result.state is ProtectionLoadState.VALID_V2
    store = ProtectedRegistryStore(hass, lock, storage_dir=storage)
    assert (await store.async_load()).state is ProtectionLoadState.VALID_V2
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = registry
    allocator._pending_adoption = set()
    allocator._protection_required = True
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}
    events: list[tuple[str, int, bool]] = []

    def record(action: str) -> None:
        """Record the durable announcement visible during publication."""
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
        assert loaded.generation is not None
        assert store.operation_snapshot_ready()
        announced = loaded.data["ledger"]["announced_conflicts"]
        events.append(
            (action, loaded.generation, allocator.code_ref("4831") in announced)
        )

    def create(*_args: Any, **kwargs: Any) -> None:
        """Record only the conflict notice, not the separate mismatch notice."""
        if kwargs["notification_id"] == conflict_notices.conflict_notification_id(
            allocator.code_ref("4831")
        ):
            record("create")

    monkeypatch.setattr(allocator_module, "async_create", create)
    monkeypatch.setattr(
        conflict_notices, "async_dismiss", lambda *_a: record("dismiss")
    )
    monkeypatch.setattr(
        cycle_requests, "verified_observation_identity", lambda *_a: ("front", 1)
    )
    monkeypatch.setattr(
        registry_mutation,
        "get_keymaster_lifecycle",
        lambda *_a: SimpleNamespace(current=True),
    )
    return allocator, store, events


def _protected_notice_cycle() -> CycleRequest:
    """Observe a code that differs from the physical booking's recorded code."""
    return CycleRequest(
        observation=CycleObservation(
            entry_id="physical",
            lockname="front",
            managed_slots=frozenset({2}),
            observed_codes={"4831": 2},
            unreadable_slots=frozenset(),
            keymaster_entry_id="front",
            keymaster_generation=1,
        ),
        adoptions=[AdoptionRequest("physical", "guest", "4831", 4, "front", 2)],
        rekeys=[],
        allocations=[],
        active_keys={"guest"},
    )


@pytest.mark.parametrize("kind", ["observed", "reissued"])
async def test_protected_alias_notice_publishes_only_after_acknowledgement(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Actual protected transactions publish creation and dismissal after storage."""
    allocator, store, events = await _protected_notice_allocator(
        hass, tmp_path / ".storage", kind, monkeypatch
    )
    created = await allocator.async_resolve_cycle(_protected_notice_cycle())
    assert created.blocked_reason is None
    assert store.loaded_result is not None
    assert events == [("create", store.loaded_result.generation, True)]
    creation_generation = events[0][1]
    cleared = await allocator.async_mark_entry_removed("booking")
    assert len(cleared.released) == 1
    assert store.loaded_result is not None
    if kind == "observed":
        assert events[-1] == ("dismiss", store.loaded_result.generation, False)
        assert events[-1][1] > creation_generation
    else:
        # A second entry's unfenced hold remains a distinct protected location.
        assert events == [("create", creation_generation, True)]


@pytest.mark.parametrize("failure", ["create", "dismiss"])
async def test_protected_notice_failed_commit_publishes_no_effect(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Real marker-write failure neither publishes a staged notice nor its state."""
    allocator, _store, events = await _protected_notice_allocator(
        hass, tmp_path / ".storage", "observed", monkeypatch
    )
    if failure == "dismiss":
        await allocator.async_resolve_cycle(_protected_notice_cycle())
        assert len(events) == 1
    baseline = copy.deepcopy(allocator._registry)
    before = list(events)
    monkeypatch.setattr(
        registry_commit, "_atomic_write_acknowledged", lambda *_a: False
    )
    if failure == "create":
        result = await allocator.async_resolve_cycle(_protected_notice_cycle())
        assert result.blocked_reason == "protective_unknown"
    else:
        result_removal = await allocator.async_mark_entry_removed("booking")
        assert result_removal.released == []
    assert events == before
    assert allocator._registry == baseline


@pytest.mark.parametrize("fail_commit", [False, True])
async def test_protected_fenced_hold_notice_withdraws_only_after_clear_ack(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_commit: bool
) -> None:
    """Keep a programmed fenced hold and dismiss only after its durable release."""
    lock = asyncio.Lock()
    registry = AllocationRegistry(code_ref_salt="fenced-hold-notice")
    ref = code_ref_for("4831", registry.code_ref_salt)
    hold_key = "old:reissued:hold-entry:front:2"
    for owner in (
        AllocationOwner(
            "booking",
            "guest",
            AllocationOrigin.ADOPTED,
            "front",
            1,
            lock_observed=True,
            first_seen="now",
            last_seen="now",
        ),
        AllocationOwner(
            "hold-entry",
            hold_key,
            AllocationOrigin.ADOPTED,
            "front",
            2,
            lock_observed=True,
            first_seen="now",
            last_seen="now",
        ),
    ):
        registry.add_owner("4831", 4, owner, ref, "now")
    registry.announced_conflicts[ref] = physical_slots(registry.records["4831"].owners)
    data: dict[str, Any] = {
        "schema_version": 1,
        "transaction_id": "a" * 32,
        "generation": 1,
        "ledger": serialize_registry_ledger(registry),
        "associations": [],
        "attestations": [],
        "pending_fences": [],
        "holds": [],
        "tombstones": [],
        "pending_config": [],
    }
    references = ledger_allocation_references(data, "hold-entry", hold_key)
    assert references is not None
    data["pending_fences"].append(
        PendingSlotFence(
            fence_id="b" * 32,
            original_km_entry_id="front",
            slot=2,
            rc_entry_id="hold-entry",
            owner_ref=references[0],
            allocation_ref=references[1],
            created_transaction_id=data["transaction_id"],
            created_generation=data["generation"],
            fence_type="allocation",
        ).to_record()
    )
    envelope = {
        "version": 2,
        "minor_version": 1,
        "key": "rental_control.code_registry",
        "data": data,
    }
    storage = tmp_path / ".storage"
    storage.mkdir()
    assert (
        await async_commit_protection_transaction(lock, storage, envelope)
    ).state is ProtectionLoadState.VALID_V2
    store = ProtectedRegistryStore(hass, lock, storage_dir=storage)
    assert (await store.async_load()).state is ProtectionLoadState.VALID_V2
    allocator = DoorCodeAllocator(hass)
    allocator._lock = lock
    allocator._registry = registry
    allocator._pending_adoption = set()
    allocator._protection_required = True
    hass.data[DOMAIN] = {PROTECTED_REGISTRY_STORE: store}
    monkeypatch.setattr(
        cycle_requests, "verified_observation_identity", lambda *_a: ("front", 1)
    )
    monkeypatch.setattr(
        registry_mutation,
        "get_keymaster_lifecycle",
        lambda *_a: SimpleNamespace(current=True),
    )
    dismissed: list[int] = []

    def dismiss(_hass: Any, notification_id: str) -> None:
        """Check acknowledged ledger and fence resolution at publication time."""
        assert notification_id == conflict_notices.conflict_notification_id(ref)
        loaded = store.loaded_result
        assert loaded is not None and loaded.data is not None
        assert loaded.generation is not None
        assert ref not in loaded.data["ledger"]["announced_conflicts"]
        assert not loaded.data["pending_fences"]
        assert len(loaded.data["tombstones"]) == 1
        dismissed.append(loaded.generation)

    monkeypatch.setattr(conflict_notices, "async_dismiss", dismiss)

    def cycle(present: bool) -> CycleRequest:
        """Build a complete verified observation of the original hold slot."""
        return CycleRequest(
            observation=CycleObservation(
                entry_id="hold-entry",
                lockname="front",
                managed_slots=frozenset({2}),
                observed_codes={"4831": 2} if present else {},
                unreadable_slots=frozenset(),
                keymaster_entry_id="front",
                keymaster_generation=1,
            ),
            adoptions=[],
            rekeys=[],
            allocations=[],
            active_keys=set(),
        )

    held = await allocator.async_resolve_cycle(cycle(True))
    assert held.blocked_reason is None
    assert any(
        owner.identity_key == hold_key
        for owner in allocator._registry.records["4831"].owners
    )
    assert dismissed == []
    assert store.loaded_result is not None
    assert store.loaded_result.data is not None
    assert ref in store.loaded_result.data["ledger"]["announced_conflicts"]
    assert len(store.loaded_result.data["pending_fences"]) == 1
    generation = store.loaded_result.generation
    if fail_commit:
        monkeypatch.setattr(
            registry_commit, "_atomic_write_acknowledged", lambda *_a: False
        )
    cleared = await allocator.async_resolve_cycle(cycle(False))
    if fail_commit:
        assert cleared.blocked_reason == "protective_unknown"
        assert dismissed == []
        assert ref in allocator._registry.announced_conflicts
        assert any(
            owner.identity_key == hold_key
            for owner in allocator._registry.records["4831"].owners
        )
        return
    assert cleared.blocked_reason is None
    assert not any(
        owner.identity_key == hold_key
        for owner in allocator._registry.records["4831"].owners
    )
    assert len(dismissed) == 1
    assert generation is not None and dismissed[0] > generation


def _v412_archive(root: Path) -> bytes:
    """Get the actual release code; CI must have complete release history."""
    revision = "c54cf90dec744ca664bbb79d726117b33756ebbf"
    try:
        archive = subprocess.run(
            ["git", "archive", "--format=tar", revision, "custom_components"],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        if "CI" in os.environ:
            pytest.fail("Git is required for the v4.1.2 compatibility fixture in CI")
        pytest.skip("Git is unavailable for the v4.1.2 compatibility fixture")
    if archive.returncode:
        if "CI" in os.environ:
            pytest.fail("Unable to extract the v4.1.2 compatibility fixture in CI")
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if toplevel.returncode or Path(toplevel.stdout.strip()).resolve() != root:
            pytest.skip("Git history is unavailable in this source distribution")
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        commit = subprocess.run(
            ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if (
            shallow.returncode == 0
            and shallow.stdout.strip() == "true"
            and commit.returncode
        ):
            pytest.skip("v4.1.2 commit is unavailable in this shallow checkout")
        pytest.fail("Unable to extract the v4.1.2 compatibility fixture")
    return archive.stdout


async def test_v412_ledger_format_without_git(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Freeze v4.1.2 ledger keys and the nonempty three-string slot shape."""
    allocator, store, events = await _protected_notice_allocator(
        hass, tmp_path / ".storage", "observed", monkeypatch
    )
    await allocator.async_resolve_cycle(_protected_notice_cycle())
    assert events and events[0][0] == "create"
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    ledger = loaded.data["ledger"]
    assert set(ledger) == {
        "schema_version",
        "updated_at",
        "code_ref_salt",
        "records",
        "announced_conflicts",
    }
    announcements = ledger["announced_conflicts"]
    assert set(announcements) == {allocator.code_ref("4831")}
    slots = announcements[allocator.code_ref("4831")]
    assert slots
    assert all(
        isinstance(slot, list)
        and len(slot) == 3
        and all(isinstance(part, str) for part in slot)
        for slot in slots
    )
    await allocator.async_mark_entry_removed("booking")
    loaded = store.loaded_result
    assert loaded is not None and loaded.data is not None
    assert loaded.data["ledger"]["announced_conflicts"] == {}


@pytest.mark.parametrize("ci", [True, False])
def test_v412_archive_policy_for_missing_shallow_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ci: bool
) -> None:
    """Missing historical commit fails CI and skips only a local shallow checkout."""
    if ci:
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)

    def run(args: list[str], **_kwargs: Any) -> Any:
        """Simulate a shallow repository missing the historical commit."""
        if "--show-toplevel" in args:
            return subprocess.CompletedProcess(args, 0, stdout=str(tmp_path))
        if "--is-shallow-repository" in args:
            return subprocess.CompletedProcess(args, 0, stdout="true\n")
        return subprocess.CompletedProcess(args, 1, stdout=b"")

    monkeypatch.setattr(subprocess, "run", run)
    if ci:
        with pytest.raises(pytest.fail.Exception, match="in CI"):
            _v412_archive(tmp_path)
    else:
        with pytest.raises(pytest.skip.Exception, match="shallow"):
            _v412_archive(tmp_path)


def test_v412_archive_policy_for_local_source_distribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Local source distributions without their own checkout can skip history."""
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 1, stdout=""),
    )
    with pytest.raises(pytest.skip.Exception, match="source distribution"):
        _v412_archive(tmp_path)


async def test_v412_loader_accepts_notice_snapshot_without_blocking_issuance(
    hass: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Load notice snapshots with the actual v4.1.2 integration and registry."""
    root = Path(__file__).resolve().parents[2]
    historical = tmp_path / "v412"
    historical.mkdir()
    with tarfile.open(fileobj=io.BytesIO(_v412_archive(root))) as package:
        package.extractall(historical, filter="data")
    allocator, store, events = await _protected_notice_allocator(
        hass, tmp_path / ".storage", "observed", monkeypatch
    )
    await allocator.async_resolve_cycle(_protected_notice_cycle())
    assert events and events[0][0] == "create"
    probe = """
import asyncio
import inspect
from pathlib import Path
import sys
from custom_components.rental_control.allocator.models import ProtectionLoadState
from custom_components.rental_control.allocator.protected_store import ProtectedRegistryStore
from custom_components.rental_control.allocator.store import RegistryStore

historical_allocator = Path.cwd().resolve() / "custom_components/rental_control/allocator"
assert Path(inspect.getfile(ProtectedRegistryStore)).resolve() == historical_allocator / "protected_store.py"
assert Path(inspect.getfile(RegistryStore)).resolve() == historical_allocator / "store.py"

class QuietProtectedStore(ProtectedRegistryStore):
    def _dismiss_status(self):
        pass

async def main():
    store = QuietProtectedStore(None, asyncio.Lock(), storage_dir=Path(sys.argv[1]))
    loaded = await store.async_load()
    assert loaded.state is ProtectionLoadState.VALID_V2
    assert store.operation_snapshot_ready()
    registry = object.__new__(RegistryStore)._registry_from_payload(loaded.data["ledger"])
    assert (sys.argv[2] in registry.announced_conflicts) == (sys.argv[3] == "yes")
    assert registry.is_available("2468", 4, "new-owner")

asyncio.run(main())
"""
    for announced in (True, False):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                probe,
                str(store._storage_dir),
                allocator.code_ref("4831"),
                "yes" if announced else "no",
            ],
            cwd=historical,
            env={
                **os.environ,
                "PYTHONPATH": str(historical),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        if announced:
            await allocator.async_mark_entry_removed("booking")


@pytest.mark.parametrize(
    "origin", (AllocationOrigin.PREFERRED, AllocationOrigin.COLLISION_RESOLVED)
)
async def test_observing_issued_code_preserves_its_provenance(
    origin: AllocationOrigin,
) -> None:
    """Observing a written booking code must not turn issuance into adoption."""
    allocator = _allocator()
    request = AllocationRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        preferred_code="1357",
        code_length=4,
        lockname="front",
        slot=1,
    )
    allocator._registry.allocate(
        request, "1357", origin, allocator.code_ref("1357"), "2026-11-21T00:00:00+00:00"
    )
    record = allocator._registry.record_for_identity("identity-a")
    assert record is not None
    original = record.owners[0]
    first_seen = original.first_seen

    result = await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1357",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )

    assert result.origin is origin
    assert record.owners == [original]
    assert original.origin is origin
    assert original.first_seen == first_seen
    assert original.lock_observed


def _reservation(
    identity_key: str,
    slot_name: str,
    code: str,
    *,
    days_offset: int = 0,
) -> Reservation:
    """Build a reservation matching a managed slot."""
    start = datetime(2026, 9, 17 + days_offset, 16, tzinfo=dt_util.UTC)
    end = start + timedelta(days=3)
    return Reservation(
        identity_key=identity_key,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        summary=f"Reserved: {slot_name}",
        slot_name=slot_name,
        display_slot_name=f"RC {slot_name}",
        slot_code=code,
    )


def _slot(
    slot: int,
    code: str,
    name: str,
    *,
    days_offset: int = 0,
) -> ManagedSlot:
    """Build a readable occupied managed slot."""
    start = datetime(2026, 9, 17 + days_offset, 16, tzinfo=dt_util.UTC)
    end = start + timedelta(days=3)
    return ManagedSlot(
        slot=slot,
        managed=True,
        status=SlotStatus.OCCUPIED,
        actual_name=name,
        actual_code=code,
        actual_code_present=True,
        actual_start=start,
        actual_end=end,
    )


def _fake_hass() -> Any:
    """Build a minimal hass object for allocator integration tests."""
    return SimpleNamespace(
        data={},
        config=fake_config(),
        config_entries=SimpleNamespace(async_entries=lambda _domain=None: []),
    )


def _allocator() -> DoorCodeAllocator:
    """Build an allocator with persistence disabled for integration tests."""
    allocator = DoorCodeAllocator(_fake_hass())
    allocator._store = cast(Any, SimpleNamespace(async_save=lambda _registry: None))
    return allocator
