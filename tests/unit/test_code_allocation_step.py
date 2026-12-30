# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the coordinator allocator adoption step."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
import logging
from types import SimpleNamespace
from typing import Any
from typing import cast

from homeassistant.util import dt as dt_util
import pytest

from custom_components.rental_control.allocator import adoption_reports
from custom_components.rental_control.allocator import allocator as allocator_module
from custom_components.rental_control.allocator import recovery
from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers import code_allocation
from custom_components.rental_control.coordinator_helpers import cycle_requests
from custom_components.rental_control.coordinator_helpers import slot_notifications
from custom_components.rental_control.coordinator_helpers import unreadable_slots
from custom_components.rental_control.coordinator_helpers.coordinator_refresh_shell import (
    CoordinatorRefreshMixin,
)
from custom_components.rental_control.coordinator_helpers.reissue import (
    AdoptionRequests,
)
from custom_components.rental_control.coordinator_helpers.reissue import (
    ReissueSuppression,
)
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import Reservation
from custom_components.rental_control.reconciliation import SlotStatus

from tests.fixtures.fake_hass import fake_config


class FakeAllocator:
    """Allocator test double that records cycle ordering."""

    def __init__(self, decline_reason: str | None = None) -> None:
        """Initialize recorded calls."""
        self.calls: list[str] = []
        self.decline_reason = decline_reason
        self.requests: list[CycleRequest] = []
        self._registry = SimpleNamespace(records={})

    async def async_resolve_cycle(self, request: CycleRequest) -> Any:
        """Record a cycle and echo adoption/allocation results."""
        self.requests.append(request)
        adopted: dict[str, Any] = {}
        allocated: dict[str, Any] = {}
        for adoption in request.adoptions:
            self.calls.append(f"adopt:{adoption.identity_key}")
            adopted[adoption.identity_key] = SimpleNamespace(
                code=adoption.code, origin=AllocationOrigin.ADOPTED, reason=None
            )
        for allocation in request.allocations:
            self.calls.append(f"allocate:{allocation.identity_key}")
            adopted_result = adopted.get(allocation.identity_key)
            if adopted_result is not None:
                allocated[allocation.identity_key] = adopted_result
                continue
            if self.decline_reason is not None:
                allocated[allocation.identity_key] = SimpleNamespace(
                    code=None,
                    origin=None,
                    reason=self.decline_reason,
                )
                continue
            allocated[allocation.identity_key] = SimpleNamespace(
                code=allocation.preferred_code,
                origin=AllocationOrigin.PREFERRED,
                reason=None,
            )
        if request.allocations:
            self.calls.append(f"unregister:{request.observation.entry_id}")
        return SimpleNamespace(
            adopted=adopted,
            allocated=allocated,
            unaccounted_slots=frozenset(),
        )


class _LocklessCoordinator(CoordinatorRefreshMixin):
    """Small coordinator stand-in for lockless allocation tests."""

    hass = SimpleNamespace()
    _entry_id = "entry-a"
    code_length = 4
    _name = "Entry A"
    _latest_res_by_key: dict[str, Reservation] = {}
    _latest_plan = None

    def __init__(self) -> None:
        """Initialize recorded sync state."""
        self.reservation = _reservation("identity-a", code="1111")
        self.synced: dict[str, Reservation] | None = None

    def _prepare_reservations_for_adoption(
        self,
        _new_calendar: list[Any],
        _managed_slots: list[ManagedSlot],
    ) -> list[Reservation]:
        """Return the test reservation."""
        return [self.reservation]

    def _apply_checkin_protection(
        self,
        reservations: list[Reservation],
        managed_slots: list[ManagedSlot] | None = None,
    ) -> None:
        """Mark the lockless reservation as checked out."""
        del managed_slots
        reservations[0].checked_out = True

    def _sync_lockless_slot_store(
        self,
        res_by_key: dict[str, Reservation],
    ) -> None:
        """Record the eligible reservations synced by lockless allocation."""
        self.synced = res_by_key


@pytest.fixture(autouse=True)
def _inert_slot_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep slot notices off the notification platform unless captured."""
    monkeypatch.setattr(
        slot_notifications, "async_create", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        slot_notifications, "async_dismiss", lambda *_args, **_kwargs: None
    )


def _unreadable_only(record: Callable[..., object]) -> Callable[..., None]:
    """Forward only unreadable-slot notices, keeping exclusion notices out."""

    def _forward(hass: Any, *args: Any, **kwargs: Any) -> None:
        """Record one notification call when it targets unreadable slots."""
        notification_id = kwargs.get("notification_id") or args[-1]
        if notification_id.startswith(f"{DOMAIN}_unreadable_slots"):
            record(hass, *args, **kwargs)

    return _forward


def _reservation(identity_key: str, code: str = "9999") -> Reservation:
    """Build a reservation for allocation-step tests."""
    start = datetime(2099, 9, 17, 16, tzinfo=dt_util.UTC)
    end = start + timedelta(days=3)
    return Reservation(
        identity_key=identity_key,
        start=start,
        end=end,
        buffered_start=start,
        buffered_end=end,
        summary="Reserved: Test Guest",
        slot_name="Test Guest",
        display_slot_name="RC Test Guest",
        slot_code=code,
    )


def _slot(slot: int, code: str, name: str = "RC Test Guest") -> ManagedSlot:
    """Build a readable occupied managed slot."""
    start = datetime(2099, 9, 17, 16, tzinfo=dt_util.UTC)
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


async def test_phase3_adopts_without_allocation(
    monkeypatch: Any,
) -> None:
    """The allocation step adopts observed codes before issuing codes."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "2222")],
        [reservation],
    )

    assert allocator.calls == [
        "adopt:identity-a",
        "allocate:identity-a",
        "unregister:entry-a",
    ]
    assert reservation.slot_code == "2222"
    assert reservation.code_source == "adopted"


@pytest.mark.parametrize(
    ("lockname", "expected"),
    [("front", set()), (None, {"identity-a"})],
)
async def test_checked_out_reservation_active_only_without_lock(
    monkeypatch: Any,
    lockname: str | None,
    expected: set[str],
) -> None:
    """A checked-out stay is swept on a lock but kept without one.

    A lock-backed entry frees the departing guest's slot, so its code is
    released. An entry without a lock has no slot to free and keeps the
    code while the event is listed (issue #847).
    """
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")
    reservation.checked_out = True

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        lockname,
        4,
        [],
        [reservation],
    )

    assert allocator.requests[0].active_keys == expected


def test_rekey_requests_are_deterministic() -> None:
    """Historical fingerprint moves use stable reservation and history order."""
    second = _reservation("identity-b", code="2222")
    second.fingerprint_history = {"old-b2", "old-b1"}
    first = _reservation("identity-a", code="1111")
    first.fingerprint_history = {"old-a2", "old-a1", "identity-a"}

    requests = cycle_requests.build_rekey_requests([second, first])

    assert requests == [
        ("old-a1", "identity-a"),
        ("old-a2", "identity-a"),
        ("old-b1", "identity-b"),
        ("old-b2", "identity-b"),
    ]


async def test_lockless_allocation_applies_checkout(
    monkeypatch: Any,
) -> None:
    """Lockless allocation marks checkout but keeps publishing the stay."""
    coordinator = _LocklessCoordinator()
    seen_checked_out: list[bool] = []

    async def _resolve_codes(
        request: code_allocation.CodeResolutionRequest,
    ) -> code_allocation.CodeResolutionResult:
        """Record whether checkout protection ran before allocation."""
        seen_checked_out.append(request.reservations[0].checked_out)
        return code_allocation.CodeResolutionResult(
            CycleObservation(
                entry_id="entry-a",
                lockname=None,
                managed_slots=frozenset(),
                observed_codes={},
                unreadable_slots=frozenset(),
            )
        )

    monkeypatch.setattr(code_allocation, "async_resolve_codes", _resolve_codes)

    await coordinator._run_lockless_allocation([])

    assert seen_checked_out == [True]
    assert coordinator.synced == {"identity-a": coordinator.reservation}
    assert coordinator._latest_res_by_key == coordinator.synced


async def test_adoption_result_is_not_overwritten(
    monkeypatch: Any,
) -> None:
    """A stale allocation cannot overwrite observed adoption output."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "2222")],
        [reservation],
    )

    assert reservation.slot_code == "2222"
    assert reservation.code_source == "adopted"


async def test_unmatched_reservation_is_held_codeless(
    monkeypatch: Any,
) -> None:
    """Reservations without an observed adoption are not left generated."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [],
        [reservation],
    )

    assert allocator.calls == []
    assert reservation.slot_code is None
    assert reservation.code_source == "unallocated"


async def test_missing_allocator_holds_reservations_codeless(
    monkeypatch: Any,
) -> None:
    """Allocator-unavailable fallback never leaves generated codes issuable."""
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: None,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [],
        [reservation],
    )

    assert reservation.slot_code is None
    assert reservation.code_source == "unallocated"


async def test_published_decline_clears_unproven_code(
    monkeypatch: Any,
) -> None:
    """A fail-closed decline clears regenerated, unproven code."""
    allocator = FakeAllocator(decline_reason="recovery_fail_closed")
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")
    reservation.published_once = True

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        None,
        4,
        [],
        [reservation],
    )

    assert reservation.slot_code is None
    assert reservation.code_source == "unallocated"


async def test_unmatched_coded_slot_does_not_withhold_issuance(
    monkeypatch: Any,
) -> None:
    """A readable code matching no reservation never shuts the entry's gate."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [
            _slot(1, "2222", ""),
            ManagedSlot(slot=2, managed=True, status=SlotStatus.FREE),
        ],
        [reservation],
    )

    assert allocator.requests[0].adoption_complete is True
    assert "allocate:identity-a" in allocator.calls
    assert reservation.slot_code == "1111"


async def test_suppressed_slot_keeps_entry_issuance_enabled(
    monkeypatch: Any,
) -> None:
    """Suppressed readable slots do not block allocation for the entry."""
    allocator = FakeAllocator()
    monkeypatch.setattr(code_allocation, "get_allocator", lambda _hass: allocator)
    target = _reservation("identity-a", code="3333")
    target.slot_name = "Target Guest"
    target.display_slot_name = "RC Target Guest"
    peer = _reservation("identity-b", code="4444")
    peer.slot_name = "Other Guest"
    peer.display_slot_name = "RC Other Guest"
    target_slot = _slot(1, "1111", "RC Target Guest")
    target_slot.persisted_identity_key = "identity-a"
    peer_slot = ManagedSlot(slot=2, managed=True, status=SlotStatus.FREE)

    await code_allocation.async_resolve_codes(
        code_allocation.CodeResolutionRequest(
            hass=SimpleNamespace(),
            entry_id="entry-a",
            lockname="front",
            code_length=4,
            managed_slots=[target_slot, peer_slot],
            reservations=[target, peer],
            suppression=ReissueSuppression(frozenset({"identity-a"}), frozenset()),
        )
    )

    assert allocator.requests[0].adoption_complete is True
    assert allocator.requests[0].adoptions == []
    assert {request.identity_key for request in allocator.requests[0].allocations} == {
        "identity-a",
        "identity-b",
    }
    assert peer.slot_code == "4444"
    assert peer.code_source == "allocated"


async def test_duplicate_unmatched_slot_does_not_withhold_issuance(
    monkeypatch: Any,
) -> None:
    """A duplicate-code slot left unmatched does not hold adoption open."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "2222"), _slot(2, "2222", "RC Other Guest")],
        [reservation],
    )

    assert allocator.requests[0].adoption_complete is True
    assert allocator.calls[0] == "adopt:identity-a"


async def test_unreadable_slots_keep_adoption_gate_pending(
    monkeypatch: Any,
) -> None:
    """Incomplete physical reads do not complete allocator adoption."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")
    unreadable = ManagedSlot(
        slot=1,
        managed=True,
        status=SlotStatus.UNKNOWN,
        actual_name=None,
        actual_code=None,
        actual_code_present=False,
    )

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [unreadable],
        [reservation],
    )

    assert allocator.calls == []
    assert reservation.slot_code is None
    assert reservation.code_source == "unallocated"


async def test_invalid_code_length_does_not_block_the_gate(
    monkeypatch: Any,
) -> None:
    """A wrong-length observed code is skipped without wedging the entry."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "22222")],
        [reservation],
    )

    assert allocator.requests[0].adoption_complete is True
    assert allocator.requests[0].adoptions == []
    assert reservation.slot_code == "1111"
    assert reservation.code_source == "allocated"


async def test_non_decimal_code_does_not_block_the_gate(
    monkeypatch: Any,
) -> None:
    """A non-decimal observed code of the right length also stays accounted."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "12AB")],
        [reservation],
    )

    assert allocator.requests[0].adoption_complete is True
    assert allocator.requests[0].adoptions == []
    assert reservation.slot_code == "1111"
    assert reservation.code_source == "allocated"


def test_invalid_code_slots_request_no_adoption() -> None:
    """Both halves of the invalid-code branch skip the slot's adoption."""
    for observed in ("22222", "12AB"):
        requests = cast(
            AdoptionRequests,
            cycle_requests.build_adoption_requests(
                "entry-a",
                "front",
                4,
                [_slot(1, observed)],
                [_reservation("identity-a", code="1111")],
            ),
        )

        assert list(requests) == []


async def test_invalid_code_slot_does_not_starve_peers(
    monkeypatch: Any,
) -> None:
    """One unreadable-length slot must not stop issuance for the entry."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    target = _reservation("identity-a", code="1111")
    target.slot_name = "Target Guest"
    target.display_slot_name = "RC Target Guest"
    peer = _reservation("identity-b", code="4444")
    peer.slot_name = "Other Guest"
    peer.display_slot_name = "RC Other Guest"
    peer_slot = ManagedSlot(slot=2, managed=True, status=SlotStatus.FREE)

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_slot(1, "22222", "RC Target Guest"), peer_slot],
        [target, peer],
    )

    assert allocator.requests[0].adoption_complete is True
    assert peer.slot_code == "4444"
    assert peer.code_source == "allocated"


async def test_unknown_slot_with_stale_code_is_not_adopted(
    monkeypatch: Any,
) -> None:
    """UNKNOWN status is unreadable even if stale code data remains."""
    allocator = FakeAllocator()
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: allocator,
    )
    reservation = _reservation("identity-a", code="1111")
    unreadable = _slot(1, "2222")
    unreadable.status = SlotStatus.UNKNOWN

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [unreadable],
        [reservation],
    )

    assert allocator.calls == []
    assert reservation.slot_code is None
    assert reservation.code_source == "unallocated"


async def test_repeated_adoption_is_idempotent() -> None:
    """Repeating the same adoption does not duplicate registry owners."""
    allocator = _allocator()
    request = AdoptionRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        code="2222",
        code_length=4,
        lockname="front",
        slot=1,
    )

    first = await allocator.async_adopt(request)
    second = await allocator.async_adopt(request)

    assert first.code == second.code == "2222"
    assert len(allocator._registry.records["2222"].owners) == 1


async def test_fingerprint_history_is_not_self_conflict() -> None:
    """A historical identity match is re-keyed before conflict detection."""
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-old",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-new",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
            fingerprint_history=frozenset({"identity-old"}),
        )
    )

    record = allocator._registry.records["2222"]
    assert [owner.identity_key for owner in record.owners] == ["identity-new"]
    assert allocator._registry.conflicts() == []


async def test_fingerprint_history_moves_from_old_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Historical owners are found across records when the code changes."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-old",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-c",
            identity_key="identity-c",
            code="2222",
            code_length=4,
            lockname="front",
            slot=3,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-b",
            identity_key="identity-b",
            code="3333",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )

    result = await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-new",
            code="3333",
            code_length=4,
            lockname="front",
            slot=1,
            fingerprint_history=frozenset({"identity-old"}),
        )
    )

    assert result.code == "3333"
    assert allocator._registry.code_for_identity("identity-old") is None
    assert allocator._registry.code_for_identity("identity-new") == "3333"
    assert [
        owner.identity_key for owner in allocator._registry.records["2222"].owners
    ] == ["identity-c"]
    assert {
        owner.identity_key for owner in allocator._registry.records["3333"].owners
    } == {
        "identity-b",
        "identity-new",
    }
    assert len(notifications) == 2


async def _sweep_slot_showing(
    allocator: DoorCodeAllocator, code: str, active_key: str
) -> None:
    """Sweep entry-a twice while its front slot 1 shows ``code``."""
    observation = CycleObservation(
        entry_id="entry-a",
        lockname="front",
        managed_slots=frozenset({1}),
        observed_codes={code: 1},
        unreadable_slots=frozenset(),
    )
    for _cycle in range(2):
        await allocator.async_sweep(observation, {active_key})


async def test_fingerprint_history_retires_old_observed_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identity coalescing retires prior keys' aliases once they are unseen."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    monkeypatch.setattr(adoption_reports, "async_dismiss", lambda *_args: None)
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-old",
            code="1111",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-old",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-c",
            identity_key="identity-c",
            code="2222",
            code_length=4,
            lockname="front",
            slot=3,
        )
    )

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-new",
            code="3333",
            code_length=4,
            lockname="front",
            slot=1,
            fingerprint_history=frozenset({"identity-old"}),
        )
    )

    old_alias = "identity-old:observed:entry-a:front:1"
    assert allocator._registry.code_for_identity(old_alias) == "2222"

    await _sweep_slot_showing(allocator, "3333", "identity-new")

    assert allocator._registry.code_for_identity(old_alias) is None
    assert allocator._registry.code_for_identity("identity-old") is None
    assert allocator._registry.code_for_identity("identity-new") == "3333"
    assert [
        owner.identity_key for owner in allocator._registry.records["2222"].owners
    ] == ["identity-c"]


async def test_identity_mismatch_keeps_observed_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed lock code wins when registry has stale code for identity."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1111",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    request = AdoptionRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        code="2222",
        code_length=4,
        lockname="front",
        slot=1,
    )

    first = await allocator.async_adopt(request)
    second = await allocator.async_adopt(request)

    assert first.code == second.code == "2222"
    assert first.reason == second.reason == "identity_code_mismatch"
    assert allocator._registry.code_for_identity("identity-a") == "1111"
    assert len(notifications) == 1

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-b",
            identity_key="identity-b",
            code="2222",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )

    observed = allocator._registry.records["2222"]
    assert len(observed.owners) == 2
    assert any(
        owner.identity_key.startswith("identity-a:observed:")
        for owner in observed.owners
    )
    assert len(notifications) == 2


def _mismatch_request(code: str, identity_key: str = "identity-a") -> AdoptionRequest:
    """Return an adoption request for slot 1 of the front lock."""
    return AdoptionRequest(
        entry_id="entry-a",
        identity_key=identity_key,
        code=code,
        code_length=4,
        lockname="front",
        slot=1,
    )


def _mismatch_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the WARNING messages logged by the allocator package."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name.startswith("custom_components.rental_control.allocator")
    ]


async def test_identity_mismatch_warns_once_with_identifiers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A repeating mismatch logs one actionable warning and one notification."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_adopt(_mismatch_request("1111"))
    caplog.set_level(logging.DEBUG)

    for _ in range(3):
        await allocator.async_adopt(_mismatch_request("2222"))

    warnings = _mismatch_warnings(caplog)
    assert len(warnings) == 1
    assert len(notifications) == 1
    observed_ref = allocator.code_ref("2222")
    recorded_ref = allocator.code_ref("1111")
    warning = warnings[0]
    for expected in ("entry-a", "front", "slot 1", observed_ref, recorded_ref):
        assert expected in warning
    assert "2222" not in warning.replace(observed_ref, "")
    assert "1111" not in warning.replace(recorded_ref, "")
    assert f"code_ref {observed_ref}" in notifications[0]
    assert f"code_ref {observed_ref}" in warning


async def test_identity_mismatch_warns_again_for_new_mismatch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A different or recurring mismatch after resolution is reported again."""
    notifications: list[str] = []
    dismissed: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    monkeypatch.setattr(
        adoption_reports,
        "async_dismiss",
        lambda _hass, notification_id: dismissed.append(notification_id),
    )
    allocator = _allocator()
    await allocator.async_adopt(_mismatch_request("1111"))
    caplog.set_level(logging.WARNING)

    await allocator.async_adopt(_mismatch_request("2222"))
    await allocator.async_adopt(_mismatch_request("3333"))
    assert len(_mismatch_warnings(caplog)) == 2

    await allocator.async_adopt(_mismatch_request("1111"))
    assert sorted(dismissed) == sorted(
        adoption_reports.identity_mismatch_notification_id(
            "entry-a", "identity-a", allocator.code_ref(code)
        )
        for code in ("2222", "3333")
    )

    await allocator.async_adopt(_mismatch_request("2222"))
    assert len(_mismatch_warnings(caplog)) == 3
    assert len(notifications) == 3


async def test_identity_mismatch_adds_no_second_owner_for_a_held_slot(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A slot whose observed code is already owned there gains no alias."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_adopt(_mismatch_request("1111"))
    await allocator.async_adopt(_mismatch_request("2222", "identity-b"))
    caplog.set_level(logging.WARNING)

    results = [await allocator.async_adopt(_mismatch_request("2222")) for _ in "ab"]

    assert [(result.code, result.reason) for result in results] == [
        ("2222", "identity_code_mismatch")
    ] * 2
    assert allocator._registry.code_for_identity("identity-a") == "1111"
    assert [
        owner.identity_key for owner in allocator._registry.records["2222"].owners
    ] == ["identity-b"]
    assert len(_mismatch_warnings(caplog)) == 1
    assert len(notifications) == 1

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-b",
            identity_key="identity-c",
            code="3333",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )
    await allocator.async_adopt(_mismatch_request("3333"))
    assert any(
        owner.identity_key.startswith("identity-a:observed:")
        for owner in allocator._registry.records["3333"].owners
    )


async def test_identity_mismatch_resolution_handles_rekeys_and_shared_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolution covers earlier fingerprints and only its own notices."""
    dismissed: list[str] = []
    monkeypatch.setattr(allocator_module, "async_create", lambda *_a, **_k: None)
    monkeypatch.setattr(
        adoption_reports,
        "async_dismiss",
        lambda _hass, notification_id: dismissed.append(notification_id),
    )
    allocator = _allocator()
    await allocator.async_adopt(_mismatch_request("1111", "identity-old"))
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-b",
            code="3333",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )
    await allocator.async_adopt(_mismatch_request("2222", "identity-old"))
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-b",
            code="2222",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-new",
            code="1111",
            code_length=4,
            lockname="front",
            slot=1,
            fingerprint_history=frozenset({"identity-old"}),
        )
    )

    old_id, shared_id = (
        adoption_reports.identity_mismatch_notification_id(
            "entry-a", identity, allocator.code_ref("2222")
        )
        for identity in ("identity-old", "identity-b")
    )
    assert old_id != shared_id
    assert allocator._reported_identity_mismatches == {
        ("entry-a", "identity-b", allocator.code_ref("2222"))
    }
    assert dismissed == [old_id]

    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-b",
            code="3333",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )
    assert dismissed == [old_id, shared_id]


async def test_mismatched_alias_rekeys_on_manual_code_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual code changes move the alias once its old code is recorded unseen."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1111",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-c",
            identity_key="identity-c",
            code="2222",
            code_length=4,
            lockname="front",
            slot=3,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-b",
            identity_key="identity-b",
            code="3333",
            code_length=4,
            lockname="front",
            slot=2,
        )
    )
    changed = AdoptionRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        code="3333",
        code_length=4,
        lockname="front",
        slot=1,
    )

    result = await allocator.async_adopt(changed)
    repeated = await allocator.async_adopt(changed)

    alias_key = "identity-a:observed:entry-a:front:1"
    successor = f"{alias_key}-1"
    assert result.code == repeated.code == "3333"
    assert allocator._registry.code_for_identity(successor) == "3333"
    assert allocator._registry.code_for_identity(alias_key) == "2222"

    await _sweep_slot_showing(allocator, "3333", "identity-a")

    assert allocator._registry.code_for_identity(alias_key) is None
    assert allocator._registry.code_for_identity(successor) == "3333"
    assert allocator._registry.code_for_identity("identity-a") == "1111"
    assert [
        owner.identity_key for owner in allocator._registry.records["2222"].owners
    ] == ["identity-c"]
    assert {
        owner.identity_key for owner in allocator._registry.records["3333"].owners
    } == {
        "identity-b",
        successor,
    }
    assert len(notifications) == 4


async def test_repeated_slot_edits_keep_every_observed_code_reserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each edit still shown elsewhere keeps its code under its own alias."""
    from custom_components.rental_control.allocator.models import ForcedReissueDirective
    from custom_components.rental_control.allocator.reissue_state import (
        find_observed_alias,
    )

    monkeypatch.setattr(allocator_module, "async_create", lambda *_a, **_k: None)
    allocator = _allocator()
    for code in ("1111", "2222", "3333", "4444"):
        await allocator.async_adopt(
            AdoptionRequest(
                entry_id="entry-a",
                identity_key="identity-a",
                code=code,
                code_length=4,
                lockname="front",
                slot=1,
            )
        )

    alias_key = "identity-a:observed:entry-a:front:1"
    assert {
        key: allocator._registry.code_for_identity(key)
        for key in (alias_key, f"{alias_key}-1", f"{alias_key}-2")
    } == {alias_key: "2222", f"{alias_key}-1": "3333", f"{alias_key}-2": "4444"}
    record, owner = find_observed_alias(
        allocator, ForcedReissueDirective("entry-a", "identity-a", "front", 1)
    )
    assert owner is not None and owner.identity_key == f"{alias_key}-2"
    assert record is not None and record.code == "4444"


async def test_reissue_selects_the_owner_of_the_code_the_slot_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slot returned to its booking's code reissues the booking's owner.

    This holds even when an earlier slot presents the same code.
    """
    from custom_components.rental_control.allocator.models import CycleObservation
    from custom_components.rental_control.allocator.models import ForcedReissueDirective
    from custom_components.rental_control.allocator.reissue_state import (
        select_reissue_owner,
    )

    monkeypatch.setattr(allocator_module, "async_create", lambda *_a, **_k: None)
    monkeypatch.setattr(adoption_reports, "async_dismiss", lambda *_args: None)
    allocator = _allocator()
    for code in ("1111", "2222", "1111"):
        await allocator.async_adopt(
            AdoptionRequest(
                entry_id="entry-a",
                identity_key="identity-a",
                code=code,
                code_length=4,
                lockname="front",
                slot=2,
            )
        )
    alias_key = "identity-a:observed:entry-a:front:2"
    assert allocator._registry.code_for_identity(alias_key) == "2222"
    directive = ForcedReissueDirective("entry-a", "identity-a", "front", 2)

    def selected(slot_codes: dict[int, str]) -> str | None:
        """Return the identity selected while the slots show ``slot_codes``."""
        observed: dict[str, int] = {}
        for slot, code in slot_codes.items():
            observed.setdefault(code, slot)
        observation = CycleObservation(
            entry_id="entry-a",
            lockname="front",
            managed_slots=frozenset({1, 2}),
            observed_codes=observed,
            unreadable_slots=frozenset(),
            slot_codes=slot_codes,
        )
        _record, owner = select_reissue_owner(allocator, directive, [], observation)
        return owner.identity_key if owner is not None else None

    assert selected({2: "1111"}) == "identity-a"
    assert selected({2: "2222"}) == alias_key
    assert selected({1: "1111", 2: "1111"}) == "identity-a"


async def test_mismatched_alias_releases_when_code_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Returning to the primary code removes the alias once recorded unseen."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    monkeypatch.setattr(adoption_reports, "async_dismiss", lambda *_args: None)
    allocator = _allocator()
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="1111",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            code="2222",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )
    await allocator.async_adopt(
        AdoptionRequest(
            entry_id="entry-c",
            identity_key="identity-c",
            code="2222",
            code_length=4,
            lockname="front",
            slot=3,
        )
    )

    returned = AdoptionRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        code="1111",
        code_length=4,
        lockname="front",
        slot=1,
    )
    alias_key = "identity-a:observed:entry-a:front:1"

    result = await allocator.async_adopt(returned)
    assert allocator._registry.code_for_identity(alias_key) == "2222"
    await _sweep_slot_showing(allocator, "1111", "identity-a")

    assert result.code == "1111"
    assert allocator._registry.code_for_identity(alias_key) is None
    assert [
        owner.identity_key for owner in allocator._registry.records["2222"].owners
    ] == ["identity-c"]
    assert allocator._registry.code_for_identity("identity-a") == "1111"
    assert len(notifications) == 2


async def test_adoption_gate_warns_without_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired adoption gate reports pending entries but still blocks issuance."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = DoorCodeAllocator(_fake_hass("entry-a"))
    allocator._store = cast(Any, SimpleNamespace(async_save=lambda _registry: None))
    allocator._gate_deadline = 0.0

    await allocator.async_register_entry("entry-a")
    allocator._gate_deadline = 1.0
    result = await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="1111",
            code_length=4,
        )
    )

    assert result.code is None
    assert result.reason == "adoption_pending"
    assert allocator.diagnostics["pending_adoption"] == ["entry-a"]
    assert notifications
    await allocator.async_unregister_entry("entry-a")
    assert allocator.diagnostics["pending_adoption"] == []


async def test_empty_accounted_cycle_opens_gate() -> None:
    """An entry with no live allocations still completes adoption."""
    allocator = _allocator()
    await allocator.async_register_entry("entry-a")

    result = await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id="entry-a",
                lockname="front",
                managed_slots=frozenset({1}),
                observed_codes={},
                unreadable_slots=frozenset(),
            ),
            adoptions=[],
            rekeys=[],
            allocations=[],
            active_keys=set(),
        )
    )

    assert result.unaccounted_slots == frozenset()
    assert allocator.diagnostics["pending_adoption"] == []


async def test_allocate_repeats_existing_identity() -> None:
    """Repeating allocation returns the same existing registry owner."""
    allocator = _allocator()
    request = AllocationRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        preferred_code="1111",
        code_length=4,
    )

    first = await allocator.async_allocate(request)
    second = await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="2222",
            code_length=4,
        )
    )

    assert first.code == second.code == "1111"
    assert first.origin is second.origin is AllocationOrigin.PREFERRED
    assert len(allocator._registry.records) == 1


async def test_collision_resolution_is_deterministic() -> None:
    """The same identity and registry produce the same replacement code."""
    first_allocator = _allocator()
    second_allocator = _allocator()
    blocker = AllocationRequest(
        entry_id="entry-a",
        identity_key="identity-a",
        preferred_code="1111",
        code_length=4,
    )
    request = AllocationRequest(
        entry_id="entry-b",
        identity_key="identity-b",
        preferred_code="1111",
        code_length=4,
    )

    await first_allocator.async_allocate(blocker)
    await second_allocator.async_allocate(blocker)
    first = await first_allocator.async_allocate(request)
    second = await second_allocator.async_allocate(request)

    assert first.code == second.code
    assert first.code != "1111"
    assert first.origin is AllocationOrigin.COLLISION_RESOLVED


async def test_feed_order_independence_from_identity_sort(
    monkeypatch: Any,
) -> None:
    """Allocation requests are submitted in identity-key order."""
    allocator = FakeAllocator()
    monkeypatch.setattr(code_allocation, "get_allocator", lambda _hass: allocator)
    later = _reservation("identity-b", code="2222")
    earlier = _reservation("identity-a", code="1111")

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        None,
        4,
        [],
        [later, earlier],
    )

    assert allocator.calls == [
        "allocate:identity-a",
        "allocate:identity-b",
        "unregister:entry-a",
    ]


async def test_exhaustion_notifies_once_per_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full code space declines issuance and reports once per cycle."""
    notifications: list[str] = []
    monkeypatch.setattr(
        code_allocation,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    monkeypatch.setattr(code_allocation, "get_allocator", lambda _hass: allocator)
    for digit in range(10):
        await allocator.async_allocate(
            AllocationRequest(
                entry_id=f"entry-{digit}",
                identity_key=f"taken-{digit}",
                preferred_code=str(digit),
                code_length=1,
            )
        )
    first = _reservation("identity-z", code="0")
    second = _reservation("identity-y", code="1")

    await code_allocation.async_resolve_codes(
        _fake_hass(),
        "entry-z",
        None,
        1,
        [],
        [first, second],
    )

    assert first.slot_code is None
    assert second.slot_code is None
    exhaustion = [
        message
        for message in notifications
        if "ran out of unused door codes" in message
    ]
    assert exhaustion == [notifications[0]]


async def test_unaccounted_slots_suppress_issuance() -> None:
    """Unreadable slots without registry owners fail closed."""
    allocator = _allocator()

    result = await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id="entry-a",
                lockname="front",
                managed_slots=frozenset({1}),
                observed_codes={},
                unreadable_slots=frozenset({1}),
            ),
            adoptions=[],
            rekeys=[],
            allocations=[
                AllocationRequest(
                    entry_id="entry-a",
                    identity_key="identity-a",
                    preferred_code="1111",
                    code_length=4,
                    lockname="front",
                    slot=1,
                )
            ],
            active_keys={"identity-a"},
        )
    )

    allocation = result.allocated["identity-a"]
    assert allocation.code is None
    assert allocation.reason == "unaccounted_slots"
    assert result.unaccounted_slots == frozenset({1})


async def test_recovery_fail_closed_for_published_identity() -> None:
    """A lost registry never replaces a previously published code."""
    allocator = _allocator()
    allocator._registry_lost = True

    result = await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="1111",
            code_length=4,
            previously_published=True,
        )
    )

    assert result.code is None
    assert result.reason == "recovery_fail_closed"


async def test_corrupt_registry_fails_closed_for_new_identity() -> None:
    """A corrupt registry blocks new issuance while a lock is unobserved."""
    allocator = _allocator()
    allocator.hass.config_entries = cast(
        Any,
        SimpleNamespace(
            async_entries=lambda _domain=None: [
                SimpleNamespace(
                    entry_id="entry-lock",
                    disabled_by=None,
                    data={
                        "keymaster_entry_id": "front",
                        "start_slot": 1,
                        "max_events": 1,
                    },
                )
            ]
        ),
    )
    allocator._registry_lost = True
    allocator._registry_missing = False

    result = await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="1111",
            code_length=4,
            previously_published=False,
        )
    )

    assert result.code is None
    assert result.reason == "recovery_fail_closed"


async def test_missing_registry_bootstraps_new_identity() -> None:
    """Missing first-run registry can persist never-published allocations."""
    saves: list[object] = []

    allocator = DoorCodeAllocator(_fake_hass())
    allocator._store = cast(
        Any,
        SimpleNamespace(async_save=lambda registry: saves.append(registry)),
    )
    allocator._registry_lost = True
    allocator._registry_missing = True

    result = await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="1111",
            code_length=4,
            previously_published=False,
        )
    )

    assert result.code == "1111"
    assert len(saves) == 1
    assert allocator.diagnostics["registry_lost"] is False


async def test_disabled_entries_do_not_hold_adoption_gate() -> None:
    """Entries that will not adopt are not seeded into the gate."""
    hass = _fake_hass("entry-a")
    hass.config_entries.async_entries = lambda _domain=None: [
        SimpleNamespace(
            entry_id="entry-a",
            disabled_by=None,
            data={"keymaster_entry_id": "front"},
        ),
        SimpleNamespace(
            entry_id="entry-disabled",
            disabled_by="user",
            data={"keymaster_entry_id": "front"},
        ),
        SimpleNamespace(
            entry_id="entry-lockless",
            disabled_by=None,
            data={"keymaster_entry_id": None},
        ),
        SimpleNamespace(
            entry_id="entry-none",
            disabled_by=None,
            data={"keymaster_entry_id": "(none)"},
        ),
    ]

    allocator = DoorCodeAllocator(hass)

    assert allocator.diagnostics["pending_adoption"] == ["entry-a"]


def _fake_hass(*entry_ids: str) -> Any:
    """Build a minimal hass object for allocator unit tests."""
    hass = SimpleNamespace()
    hass.data = {}
    hass.config = fake_config()
    entries = [SimpleNamespace(entry_id=entry_id) for entry_id in entry_ids]
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain=None: entries)
    return hass


def _allocator() -> DoorCodeAllocator:
    """Build an allocator with persistence disabled for unit tests."""
    allocator = DoorCodeAllocator(_fake_hass())
    allocator._store = cast(Any, SimpleNamespace(async_save=lambda _registry: None))
    return allocator


class _UnaccountedAllocator(FakeAllocator):
    """Allocator double that reports a fixed unaccounted slot set."""

    def __init__(self, unaccounted: frozenset[int]) -> None:
        """Initialize with the slots to report as unaccounted."""
        super().__init__()
        self.unaccounted = unaccounted

    async def async_resolve_cycle(self, request: CycleRequest) -> Any:
        """Echo the base result with the configured unaccounted slots."""
        result = await super().async_resolve_cycle(request)
        return SimpleNamespace(
            adopted=result.adopted,
            allocated=result.allocated,
            unaccounted_slots=self.unaccounted,
        )


def _notifying_hass() -> Any:
    """Build a hass double that looks capable of persistent notifications."""
    hass = _fake_hass()
    hass.bus = SimpleNamespace()
    return hass


def _unreadable_slot(slot: int) -> ManagedSlot:
    """Build a managed slot that reports no readable state."""
    return ManagedSlot(
        slot=slot,
        managed=True,
        status=SlotStatus.UNKNOWN,
        actual_name=None,
        actual_code=None,
        actual_code_present=False,
    )


async def test_unreadable_slots_raise_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unreadable managed slots notify the operator by slot number."""
    created: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_create",
        _unreadable_only(
            lambda _hass, message, **kwargs: created.append((message, kwargs))
        ),
    )
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: _UnaccountedAllocator(frozenset({5, 3})),
    )

    await code_allocation.async_resolve_codes(
        _notifying_hass(),
        "entry-a",
        "front",
        4,
        [_unreadable_slot(3), _unreadable_slot(5)],
        [_reservation("identity-a", code="1111")],
    )

    assert len(created) == 1
    message, kwargs = created[0]
    assert "slots 3, 5" in message
    assert "entry-a" in message
    assert "front" in message
    assert "withheld" in message
    assert "ALL Rental Control entries" in message
    assert "restore readable Keymaster entities" in message
    assert kwargs["notification_id"] == f"{DOMAIN}_unreadable_slots_entry-a"


async def test_unreadable_slots_notification_names_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The notification names the entry; the log keeps the entry id."""
    entry_id = "0123456789abcdef0123456789abcdef"
    created: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_create",
        _unreadable_only(
            lambda _hass, message, **kwargs: created.append((message, kwargs))
        ),
    )
    hass = _notifying_hass()
    entry = SimpleNamespace(entry_id=entry_id, title="Unit A", data={}, options={})
    hass.config_entries.async_get_entry = lambda requested: (
        entry if requested == entry_id else None
    )

    unreadable_slots.report_unreadable_slots(hass, entry_id, "front", [3])

    assert len(created) == 1
    message, _kwargs = created[0]
    assert "Unit A" in message
    assert entry_id not in message


async def test_owned_unreadable_slot_keeps_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable slot owned in the registry still blocks and still warns.

    The owner's code was never observed on the lock, so the slot may hold
    a different code nobody accounts for.
    """
    created: list[tuple[str, dict[str, Any]]] = []
    dismissed: list[str] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_create",
        _unreadable_only(
            lambda _hass, message, **kwargs: created.append((message, kwargs))
        ),
    )
    monkeypatch.setattr(
        slot_notifications,
        "async_dismiss",
        _unreadable_only(
            lambda _hass, notification_id: dismissed.append(notification_id)
        ),
    )
    allocator = _allocator()
    monkeypatch.setattr(code_allocation, "get_allocator", lambda _hass: allocator)
    await allocator.async_allocate(
        AllocationRequest(
            entry_id="entry-a",
            identity_key="identity-a",
            preferred_code="1111",
            code_length=4,
            lockname="front",
            slot=1,
        )
    )

    await code_allocation.async_resolve_codes(
        _notifying_hass(),
        "entry-a",
        "front",
        4,
        [_unreadable_slot(1)],
        [_reservation("identity-a", code="1111")],
    )

    assert dismissed == []
    assert len(created) == 1
    assert "slot 1" in created[0][0]
    assert allocator._pending_adoption_slots == {"entry-a": frozenset({1})}


async def test_unreadable_notification_dismissed_when_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repaired slot dismisses the stale unreadable-slot notification."""
    dismissed: list[str] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_dismiss",
        _unreadable_only(
            lambda _hass, notification_id: dismissed.append(notification_id)
        ),
    )
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: _UnaccountedAllocator(frozenset()),
    )

    await code_allocation.async_resolve_codes(
        _notifying_hass(),
        "entry-a",
        "front",
        4,
        [],
        [_reservation("identity-a", code="1111")],
    )

    assert dismissed == [f"{DOMAIN}_unreadable_slots_entry-a"]


async def test_unreadable_notification_skipped_without_bus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Home-Assistant callers never touch the notification platform."""
    calls: list[str] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_create",
        _unreadable_only(lambda *_args, **_kwargs: calls.append("create")),
    )
    monkeypatch.setattr(
        slot_notifications,
        "async_dismiss",
        _unreadable_only(lambda *_args, **_kwargs: calls.append("dismiss")),
    )
    monkeypatch.setattr(
        code_allocation,
        "get_allocator",
        lambda _hass: _UnaccountedAllocator(frozenset({1})),
    )

    await code_allocation.async_resolve_codes(
        SimpleNamespace(),
        "entry-a",
        "front",
        4,
        [_unreadable_slot(1)],
        [_reservation("identity-a", code="1111")],
    )

    assert calls == []


def test_dismiss_unreadable_slots_uses_entry_notification_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry teardown clears the entry's own unreadable-slot notification."""
    dismissed: list[str] = []
    monkeypatch.setattr(
        slot_notifications,
        "async_dismiss",
        _unreadable_only(
            lambda _hass, notification_id: dismissed.append(notification_id)
        ),
    )

    unreadable_slots.dismiss_unreadable_slots(_notifying_hass(), "entry-a")
    unreadable_slots.dismiss_unreadable_slots(SimpleNamespace(), "entry-b")

    assert dismissed == [f"{DOMAIN}_unreadable_slots_entry-a"]


async def test_adoption_gate_message_uses_sanitized_readiness_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adoption gate notification directs users to sanitized readiness."""
    notifications: list[str] = []
    monkeypatch.setattr(
        allocator_module,
        "async_create",
        lambda _hass, message, **_kwargs: notifications.append(message),
    )
    allocator = _allocator()
    await allocator.async_register_entry("entry-a")

    await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id="entry-a",
                lockname="front",
                managed_slots=frozenset({1, 2}),
                observed_codes={},
                unreadable_slots=frozenset({2, 1}),
            ),
            adoptions=[],
            rekeys=[],
            allocations=[],
            active_keys=set(),
        )
    )

    assert allocator._pending_adoption_slots == {"entry-a": frozenset({1, 2})}

    allocator._gate_deadline = 1.0
    allocator._gate_warning_sent = False
    allocator._warn_if_gate_expired()

    assert len(notifications) == 1
    assert "Review the Keymaster readiness status" in notifications[0]
    assert "entry-a" not in notifications[0]
    assert "waiting to read the door codes" in notifications[0]


async def test_adopted_entry_clears_blocking_slot_tracking() -> None:
    """A clean cycle drops the entry's recorded blocking slots."""
    allocator = _allocator()
    allocator._pending_adoption_slots["entry-a"] = frozenset({1})

    await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id="entry-a",
                lockname="front",
                managed_slots=frozenset({1}),
                observed_codes={},
                unreadable_slots=frozenset(),
            ),
            adoptions=[],
            rekeys=[],
            allocations=[],
            active_keys=set(),
            adoption_complete=True,
        )
    )

    assert allocator._pending_adoption_slots == {}
    assert recovery.describe_pending_entry(allocator, "entry-a") == "entry-a"
