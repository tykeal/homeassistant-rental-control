# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""The re-issue preview honours exclusions without ever changing them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.rental_control.allocator import reissue_preview
from custom_components.rental_control.allocator.models import CycleObservation
from custom_components.rental_control.allocator.models import ReissuePreviewRequest
from custom_components.rental_control.const import CONF_EXCLUDED_SLOTS
from custom_components.rental_control.coordinator_helpers import reissue
from custom_components.rental_control.coordinator_helpers import slot_exclusions

_DEAD_SLOT = 11


@pytest.fixture(autouse=True)
def _isolate_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the coordinator-facing collaborators with inert stubs."""
    monkeypatch.setattr(
        reissue_preview, "observe_managed_slots_without_mutation", lambda _c: []
    )
    monkeypatch.setattr(
        reissue_preview,
        "build_preview_request",
        lambda *_a, **_k: ReissuePreviewRequest("entry", None, None, 4, None, None),
    )
    monkeypatch.setattr(
        reissue_preview.cycle_requests,
        "build_cycle_observation",
        lambda entry_id, lockname, _slots: CycleObservation(
            entry_id=entry_id,
            lockname=lockname,
            managed_slots=frozenset({10, _DEAD_SLOT}),
            observed_codes={},
            unreadable_slots=frozenset({_DEAD_SLOT}),
        ),
    )


def _coordinator(excluded: list[dict[str, Any]]) -> SimpleNamespace:
    """Build a coordinator stand-in whose entry carries the exclusions."""
    entry = SimpleNamespace(
        entry_id="entry-a", data={CONF_EXCLUDED_SLOTS: excluded}, options={}
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry=lambda entry_id: entry if entry_id == "entry-a" else None,
            async_entries=lambda _domain=None: [entry],
            async_update_entry=_unexpected,
        )
    )
    return SimpleNamespace(hass=hass, code_length=4)


def _unexpected(*args: Any, **kwargs: Any) -> None:
    """Fail if the preview path tries to persist anything."""
    raise AssertionError("the preview path must not write config entry data")


def _allocator() -> SimpleNamespace:
    """Build an allocator stand-in that passes the pre-observation gates."""
    return SimpleNamespace(
        hass=SimpleNamespace(),
        _pending_adoption=set(),
        _observed_locks={},
        _registry_lost=False,
        _registry=SimpleNamespace(records={}),
        async_preview_reissue=_preview_ok,
    )


async def _preview_ok(_request: Any) -> str:
    """Stand in for a successful allocator preview."""
    return "preview"


def _target() -> reissue.ReissueTarget:
    """Build a re-issue target for the readable slot."""
    return reissue.ReissueTarget(
        entry_id="entry-a",
        identity_key=None,
        lockname="front",
        slot=10,
        target_key="front:10",
        checked_in=False,
    )


async def test_preview_refuses_while_the_dead_slot_is_not_excluded() -> None:
    """Without an exclusion the preview still reports unaccounted slots."""
    _, preview = await reissue_preview.preview_request_and_result(
        _allocator(), _coordinator([]), _target()
    )

    assert preview.reason == "unaccounted_slots"


async def test_preview_proceeds_once_the_dead_slot_is_excluded() -> None:
    """An exclusion releases the preview gate exactly as it does issuance."""
    _, preview = await reissue_preview.preview_request_and_result(
        _allocator(), _coordinator([{"slot": _DEAD_SLOT}]), _target()
    )

    assert preview == "preview"


async def test_preview_never_revalidates_or_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview reads exclusions only; the cycle owns their lifecycle."""
    calls: list[str] = []

    def _record(name: str) -> Any:
        """Record a lifecycle call the preview must never make."""

        def _call(*_args: Any, **_kwargs: Any) -> Any:
            """Record this lifecycle call and return an inert result."""
            calls.append(name)
            return ({}, {}) if name == "revalidate" else False

        return _call

    monkeypatch.setattr(slot_exclusions, "revalidate", _record("revalidate"))
    monkeypatch.setattr(slot_exclusions, "persist_excluded_slots", _record("persist"))

    await reissue_preview.preview_request_and_result(
        _allocator(), _coordinator([{"slot": _DEAD_SLOT}]), _target()
    )

    assert calls == []


@pytest.mark.parametrize(
    ("pending", "lost", "expected_reason"),
    (
        ({"entry-a"}, False, "adoption_pending"),
        (set(), True, "recovery_fail_closed"),
    ),
)
async def test_preview_stops_before_observation_when_allocator_is_gated(
    monkeypatch: pytest.MonkeyPatch,
    pending: set[str],
    lost: bool,
    expected_reason: str,
) -> None:
    """Pending adoption and registry loss never reach the allocator preview."""
    allocator = _allocator()
    allocator._pending_adoption = pending
    allocator._registry_lost = lost
    allocator.async_preview_reissue = _unexpected
    _, preview = await reissue_preview.preview_request_and_result(
        allocator, _coordinator([]), _target()
    )

    assert preview.reason == expected_reason


async def test_preview_fails_closed_when_current_observation_is_unaccounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview cannot bypass the issuance eligibility gate."""
    monkeypatch.setattr(
        reissue_preview.issuance_observation,
        "blocking_slots",
        lambda *_a, **_k: frozenset({10}),
    )
    allocator = _allocator()
    _, preview = await reissue_preview.preview_request_and_result(
        allocator,
        _coordinator([{"slot": _DEAD_SLOT}]),
        _target(),
    )

    assert preview.reason == "unaccounted_slots"


async def test_preview_refuses_an_unreadable_claimed_slot() -> None:
    """A registry claim does not open the preview gate; the refresh's won't."""
    allocator = _allocator()
    owner = SimpleNamespace(
        entry_id="entry-a", lockname="front", slot=_DEAD_SLOT, lock_observed=True
    )
    allocator._registry = SimpleNamespace(
        records={"code": SimpleNamespace(owners=[owner])}
    )

    _, preview = await reissue_preview.preview_request_and_result(
        allocator, _coordinator([]), _target()
    )

    assert preview.reason == "unaccounted_slots"


async def test_preview_proceeds_past_a_slot_rc_is_clearing() -> None:
    """A masked slot RC is clearing keeps its code reserved, not the gate shut."""
    allocator = _allocator()
    allocator._read_locks = {
        "entry-a": (SimpleNamespace(lockname="front"), {_DEAD_SLOT: "4321"}, None)
    }
    coordinator = _coordinator([])
    coordinator.event_overrides = SimpleNamespace(
        _pending_clear_slots={_DEAD_SLOT: "op"}
    )

    _, preview = await reissue_preview.preview_request_and_result(
        allocator, coordinator, _target()
    )

    assert preview == "preview"
