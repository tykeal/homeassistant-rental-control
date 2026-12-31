# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""A lock-link round trip keeps the codes of checked-in guests (#1027)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control.allocator.allocator import DoorCodeAllocator
from custom_components.rental_control.allocator.associations import AssociationTuple
from custom_components.rental_control.allocator.lock_link_transition import LockLinkKind
from custom_components.rental_control.allocator.lock_link_transition import (
    LockLinkTarget,
)
from custom_components.rental_control.allocator.lock_link_transition import (
    async_commit_lock_link_transition,
)
from custom_components.rental_control.allocator.models import AdoptionRequest
from custom_components.rental_control.allocator.models import AllocationOrigin
from custom_components.rental_control.allocator.models import AllocationOwner
from custom_components.rental_control.allocator.models import AllocationRequest
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import CycleRequest
from custom_components.rental_control.allocator.protected_store import (
    ProtectedRegistryStore,
)
from custom_components.rental_control.allocator.registry_mutation import clone_allocator
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers.config_update import (
    AssociationApplyState,
)
from custom_components.rental_control.coordinator_helpers.config_update import (
    project_lock_link,
)

from tests.integration.test_lock_link_transition import LOCKLESS
from tests.integration.test_lock_link_transition import NOW
from tests.integration.test_lock_link_transition import VERIFIED
from tests.integration.test_lock_link_transition import E
from tests.integration.test_lock_link_transition import _durable
from tests.integration.test_lock_link_transition import _identities
from tests.integration.test_lock_link_transition import _restart
from tests.integration.test_lock_link_transition import _seed
from tests.integration.test_lock_link_transition import _verified

GUEST = "guest"
RESOLVED = "resolved-guest"
CASUAL = "casual"
ALIAS = "guest:observed:rc-e:km-a:6"


def _booked(
    identity: str, origin: AllocationOrigin, slot: int, lock: str = "km-a"
) -> AllocationOwner:
    """Return one lock-bound owner issued with ``origin``."""
    return AllocationOwner(
        entry_id=E,
        identity_key=identity,
        origin=origin,
        lockname=lock,
        slot=slot,
        lock_observed=True,
        first_seen=NOW,
        last_seen=NOW,
    )


async def _seed_checked_in(
    hass: Any, tmp_path: Path
) -> tuple[DoorCodeAllocator, ProtectedRegistryStore]:
    """Seed an entry on km-a whose checked-in guests hold codes there."""
    allocator, store = await _seed(
        hass,
        tmp_path,
        {E: _verified("km-a")},
        [
            ("1111", _booked(GUEST, AllocationOrigin.PREFERRED, 3)),
            ("2222", _booked(RESOLVED, AllocationOrigin.COLLISION_RESOLVED, 4)),
            ("3333", _booked(CASUAL, AllocationOrigin.PREFERRED, 5)),
            ("4444", _booked(ALIAS, AllocationOrigin.ADOPTED, 6)),
        ],
        fenced={GUEST: "km-a"},
    )
    allocator._protection_required = True
    hass.data[DOMAIN][E] = {
        COORDINATOR: SimpleNamespace(
            _latest_res_by_key={
                GUEST: SimpleNamespace(protected_active=True),
                RESOLVED: SimpleNamespace(protected_active=True),
                CASUAL: SimpleNamespace(protected_active=False),
            }
        )
    }
    return allocator, store


async def _move(
    hass: Any,
    allocator: DoorCodeAllocator,
    old: AssociationTuple,
    target: LockLinkTarget,
    kind: LockLinkKind,
) -> AssociationTuple:
    """Commit and project one lock-link change; return the new tuple."""
    outcome = await async_commit_lock_link_transition(allocator, E, old, target, kind)
    assert outcome.committed and outcome.transaction is not None
    new = outcome.transaction.changes[0].new
    assert (
        project_lock_link(hass, E, old, new)
        is AssociationApplyState.CONFIG_WRITE_SCHEDULED
    )
    return new


def _wants(identity: str, code: str, lock: str | None, slot: int | None) -> Any:
    """Ask for a code whose generator now prefers ``code``."""
    return AllocationRequest(
        entry_id=E,
        identity_key=identity,
        preferred_code=code,
        code_length=4,
        lockname=lock,
        slot=slot,
    )


async def _cycle(
    allocator: DoorCodeAllocator,
    lock: str | None,
    allocations: list[AllocationRequest],
    *,
    observed: dict[str, int] | None = None,
    adoptions: list[AdoptionRequest] | None = None,
) -> dict[str, str | None]:
    """Run one cycle and return each requested identity's code."""
    observed = observed or {}
    result = await allocator.async_resolve_cycle(
        CycleRequest(
            observation=CycleObservation(
                entry_id=E,
                lockname=lock,
                managed_slots=frozenset({3, 4, 5}) if lock else frozenset(),
                observed_codes=observed,
                unreadable_slots=frozenset(),
                slot_codes={slot: code for code, slot in observed.items()},
            ),
            adoptions=adoptions or [],
            rekeys=[],
            allocations=allocations,
            active_keys={item.identity_key for item in allocations},
        )
    )
    codes = {key: value.code for key, value in result.allocated.items()}
    codes.update({key: value.code for key, value in result.adopted.items()})
    return codes


@pytest.fixture
def _no_observation_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept the hand-built observations these cycles use."""
    monkeypatch.setattr(
        "custom_components.rental_control.allocator.issuance.observation_preflight",
        lambda *_args: None,
    )


async def test_switch_to_lockless_carries_checked_in_codes(
    hass, tmp_path: Path, _no_observation_preflight: None
) -> None:
    """Checked-in guests keep their codes; other stays are re-issued."""
    allocator, store = await _seed_checked_in(hass, tmp_path)
    # A session copy from an unusable registry predates the carried owners.
    allocator._unverified_session = clone_allocator(allocator)

    await _move(
        hass,
        allocator,
        _verified("km-a"),
        LockLinkTarget(LOCKLESS, None, None),
        LockLinkKind.SWITCH,
    )

    assert _identities(allocator) == {GUEST: None, RESOLVED: None}
    assert allocator._unverified_session is None
    durable = {
        owner["identity_key"]: owner
        for record in _durable(store)["ledger"]["records"]
        for owner in record["owners"]
    }
    assert {key: owner["lockname"] for key, owner in durable.items()} == {
        GUEST: None,
        RESOLVED: None,
    }
    assert durable[RESOLVED]["origin"] == "collision_resolved"
    assert _durable(store)["pending_fences"] == []

    codes = await _cycle(
        allocator,
        None,
        [
            _wants(GUEST, "9001", None, None),
            _wants(RESOLVED, "9002", None, None),
            _wants(CASUAL, "9003", None, None),
        ],
    )
    assert codes == {GUEST: "1111", RESOLVED: "2222", CASUAL: "9003"}


@pytest.mark.parametrize(
    ("lock", "observed", "adopt"),
    [
        pytest.param("km-a", {"1111": 3, "2222": 4}, True, id="same-lock-kept"),
        pytest.param("km-a", {}, False, id="same-lock-cleared"),
        pytest.param("km-a", {"1111": 3, "2222": 4}, False, id="same-lock-renamed"),
        pytest.param("km-b", {}, False, id="other-lock"),
    ],
)
async def test_round_trip_programs_the_carried_codes(
    hass,
    tmp_path: Path,
    _no_observation_preflight: None,
    lock: str,
    observed: dict[str, int],
    adopt: bool,
) -> None:
    """Adding a lock back programs the codes the guests were given."""
    allocator, store = await _seed_checked_in(hass, tmp_path)
    lockless = await _move(
        hass,
        allocator,
        _verified("km-a"),
        LockLinkTarget(LOCKLESS, None, None),
        LockLinkKind.SWITCH,
    )
    await _move(
        hass,
        allocator,
        lockless,
        LockLinkTarget(VERIFIED, lock, "Front Door"),
        LockLinkKind.ADD_LOCK,
    )
    assert _identities(allocator) == {GUEST: None, RESOLVED: None}

    adoptions = (
        [
            AdoptionRequest(E, identity, code, 4, lock, slot)
            for identity, (code, slot) in (
                (GUEST, ("1111", 3)),
                (RESOLVED, ("2222", 4)),
            )
        ]
        if adopt
        else []
    )
    codes = await _cycle(
        allocator,
        lock,
        [
            _wants(GUEST, "9001", lock, 3),
            _wants(RESOLVED, "9002", lock, 4),
            _wants(CASUAL, "9003", lock, 5),
        ],
        observed=observed,
        adoptions=adoptions,
    )
    assert codes[GUEST] == "1111"
    assert codes[RESOLVED] == "2222"
    assert codes[CASUAL] == "9003", codes
    # The protected store acknowledged the cycle, adoption included.
    durable = {
        owner["identity_key"]: owner["lockname"]
        for record in _durable(store)["ledger"]["records"]
        for owner in record["owners"]
    }
    assert durable == _identities(allocator)
    if adopt:
        assert durable[GUEST] == durable[RESOLVED] == lock


async def test_carried_codes_survive_a_restart(
    hass, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carried owners are durable, not only in memory."""
    allocator, _store = await _seed_checked_in(hass, tmp_path)
    await _move(
        hass,
        allocator,
        _verified("km-a"),
        LockLinkTarget(LOCKLESS, None, None),
        LockLinkKind.SWITCH,
    )
    restarted = await _restart(hass, tmp_path, monkeypatch)
    assert _identities(restarted) == {GUEST: None, RESOLVED: None}


async def test_switch_without_a_loaded_coordinator_releases_as_before(
    hass, tmp_path: Path
) -> None:
    """With no known check-in, a switch releases every lock-bound owner."""
    allocator, _store = await _seed_checked_in(hass, tmp_path)
    hass.data[DOMAIN].pop(E)
    await _move(
        hass,
        allocator,
        _verified("km-a"),
        LockLinkTarget(LOCKLESS, None, None),
        LockLinkKind.SWITCH,
    )
    assert _identities(allocator) == {}
