# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for lifecycle-driven Keymaster feedback listener binding."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from typing import cast
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

import custom_components.rental_control as integration
from custom_components.rental_control import keymaster_feedback_listener
from custom_components.rental_control.const import COORDINATOR
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import UNSUB_LISTENERS
from custom_components.rental_control.keymaster_identity import CapabilityResolution
from custom_components.rental_control.keymaster_identity import CapabilityStatus
from custom_components.rental_control.keymaster_identity import (
    build_capability_identity,
)


@pytest.mark.asyncio
async def test_listener_rebinds_exact_current_ids_and_unsubscribes_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lifecycle refresh replaces one tracker without adding slug IDs."""
    hass = MagicMock()
    entry = MagicMock(entry_id="rc-entry", unique_id="public-id")
    coordinator = SimpleNamespace(
        lockname=None,
        keymaster_runtime_enabled=True,
        start_slot=20,
        max_events=4,
    )
    entry_data = {COORDINATOR: coordinator, UNSUB_LISTENERS: []}
    listeners = cast(list[object], entry_data[UNSUB_LISTENERS])
    hass.data = {DOMAIN: {entry.entry_id: entry_data}}
    lifecycle = SimpleNamespace(generation=7)
    lifecycle.current = {
        "text.code_slots:21.name": CapabilityResolution(
            build_capability_identity(
                "km-entry", "text.code_slots:21.name", generation=7
            ),
            CapabilityStatus.READY,
            "text.area_label",
        ),
        "text.code_slots:23.pin": CapabilityResolution(
            build_capability_identity(
                "km-entry", "text.code_slots:23.pin", generation=7
            ),
            CapabilityStatus.READY,
            "text.custom_pin",
        ),
    }
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "get_keymaster_lifecycle",
        lambda *_args: lifecycle,
    )
    monkeypatch.setattr(
        keymaster_feedback_listener.CapabilityRegistryIndex,
        "build",
        lambda _hass: object(),
    )
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "resolve_capability_identity",
        lambda _hass, identity, registry_index: next(
            resolution
            for resolution in lifecycle.current.values()
            if resolution.identity is not None
            and resolution.identity.property_key == identity.property_key
        ),
    )
    tracked: list[tuple[list[str], object]] = []
    unsubscribed: list[int] = []

    def track(_hass, entity_ids, _callback):
        """Capture the exact tracker input and return an observable unsubscribe."""
        index = len(tracked)
        tracked.append((list(entity_ids), _callback))
        return lambda: unsubscribed.append(index)

    monkeypatch.setattr(
        keymaster_feedback_listener, "async_track_state_change_event", track
    )

    await integration.async_start_listener(hass, entry)

    assert tracked[0][0] == ["text.area_label", "text.custom_pin"]
    assert len(listeners) == 1

    lifecycle.current = {
        "text.code_slots:21.name": CapabilityResolution(
            build_capability_identity(
                "km-entry", "text.code_slots:21.name", generation=7
            ),
            CapabilityStatus.READY,
            "text.renamed_label",
        )
    }
    await integration.async_start_listener(hass, entry)

    assert unsubscribed == [0]
    assert tracked[1][0] == ["text.renamed_label"]
    assert len(listeners) == 1

    lifecycle.current = {}
    await integration.async_start_listener(hass, entry)

    assert unsubscribed == [0, 1]
    assert len(tracked) == 2
    assert listeners == []


async def test_lifecycle_callback_rebinds_only_its_current_generation(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Late rebind tasks cannot act after lifecycle generation advances."""
    entry = MagicMock(entry_id="rc-entry", unique_id="public-id")
    entry.async_create_task = lambda _hass, coro, *, name: hass.async_create_task(
        coro, name=name
    )
    coordinator = MagicMock()
    lifecycle = SimpleNamespace(generation=8)
    entry_data = {COORDINATOR: coordinator}
    hass.data[DOMAIN] = {entry.entry_id: entry_data}
    start_listener = AsyncMock()
    listener_started = asyncio.Event()
    continue_listener = asyncio.Event()

    async def blocked_start_listener(*_args, **_kwargs):
        """Hold the rebind so coordinator replacement races its completion."""
        listener_started.set()
        await continue_listener.wait()

    start_listener.side_effect = blocked_start_listener
    arm_readability = MagicMock()
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "get_keymaster_lifecycle",
        lambda *_args: lifecycle,
    )
    monkeypatch.setattr(
        keymaster_feedback_listener, "async_start_listener", start_listener
    )
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "async_arm_startup_readability_refresh",
        arm_readability,
    )
    on_resolved = integration._lifecycle_listener_callback(hass, entry, coordinator)

    on_resolved(7, {})
    await hass.async_block_till_done()
    start_listener.assert_not_awaited()

    on_resolved(8, {})
    await listener_started.wait()
    entry_data[COORDINATOR] = MagicMock()
    continue_listener.set()
    await hass.async_block_till_done()
    start_listener.assert_awaited_once()
    arm_readability.assert_not_called()


@pytest.mark.asyncio
async def test_verified_listener_unsubscribes_when_registry_address_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry rename during subscription cannot publish stale feedback."""
    hass = MagicMock()
    entry = MagicMock(entry_id="rc-entry", unique_id="public-id")
    coordinator = SimpleNamespace(lockname=None, keymaster_runtime_enabled=True)
    entry_data = {COORDINATOR: coordinator, UNSUB_LISTENERS: []}
    hass.data = {DOMAIN: {entry.entry_id: entry_data}}
    lifecycle = SimpleNamespace(generation=7, request_refresh=MagicMock())
    identity = build_capability_identity(
        "km-entry", "text.code_slots:21.name", generation=7
    )
    lifecycle.current = {
        "text.code_slots:21.name": CapabilityResolution(
            identity, CapabilityStatus.READY, "text.original_name"
        )
    }
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "get_keymaster_lifecycle",
        lambda *_args: lifecycle,
    )
    monkeypatch.setattr(
        keymaster_feedback_listener.CapabilityRegistryIndex,
        "build",
        lambda _hass: object(),
    )
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "resolve_capability_identity",
        lambda *_args, **_kwargs: CapabilityResolution(
            identity,
            CapabilityStatus.READY,
            "text.renamed_name",
        ),
    )
    unsubscribe_calls: list[bool] = []
    monkeypatch.setattr(
        keymaster_feedback_listener,
        "async_track_state_change_event",
        lambda *_args: lambda: unsubscribe_calls.append(True),
    )

    await keymaster_feedback_listener.async_start_listener(
        hass,
        entry,
        expected_coordinator=coordinator,
        expected_lifecycle=lifecycle,
        expected_generation=7,
    )

    assert unsubscribe_calls == [True]
    assert entry_data[UNSUB_LISTENERS] == []
    assert "keymaster_state_listener_unsub" not in entry_data
    lifecycle.request_refresh.assert_called_once_with()


def test_shared_lock_name_routes_keypad_events_by_linked_entry_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two Keymaster locks with one name slug only feed the linked entry."""
    from homeassistant.util import slugify

    from custom_components.rental_control import listeners
    from custom_components.rental_control.allocator.associations import AssociationMode
    from custom_components.rental_control.allocator.associations import AssociationTuple
    from custom_components.rental_control.const import CONF_LOCK_ENTRY
    from custom_components.rental_control.keymaster_runtime import derived_lock_name
    from custom_components.rental_control.keymaster_topology import VerifiedSlotSource

    keymaster_entries = {
        entry_id: SimpleNamespace(
            entry_id=entry_id, domain="keymaster", data={"lockname": "Front Door"}
        )
        for entry_id in ("km-linked", "km-other")
    }
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=keymaster_entries.get)
    )
    data = AssociationTuple(
        legacy_lock_selection_present=True,
        legacy_lock_selection_raw="Stale Copy",
        verified_keymaster_entry_id="km-linked",
        association_generation=1,
        association_transaction_id="a" * 32,
        mode=AssociationMode.VERIFIED,
    ).merge_into_config({CONF_LOCK_ENTRY: "Stale Copy"})
    config_entry = SimpleNamespace(entry_id="rc-entry", data=data)
    lockname = derived_lock_name(hass, data)
    assert lockname == "Front Door"
    coordinator = SimpleNamespace(
        lockname=slugify(lockname), monitored_locknames=frozenset({"front_door"})
    )
    source = VerifiedSlotSource(
        entry=cast(Any, keymaster_entries["km-linked"]),
        lock_entity_id="lock.linked_front_door",
        lockname=lockname,
        name_capability=cast(Any, None),
        lifecycle_generation=1,
    )
    forwarded: list[object] = []
    monkeypatch.setattr(
        listeners, "coordinator_keymaster_runtime_enabled", lambda _c: True
    )
    monkeypatch.setattr(listeners, "protected_registry_active", lambda _h: True)
    monkeypatch.setattr(listeners, "_event_should_be_rejected", lambda *_a: False)
    monkeypatch.setattr(listeners, "verified_event_sources", lambda *_a: (source,))
    monkeypatch.setattr(listeners, "event_slot_name_matches", lambda *_a: True)
    monkeypatch.setattr(
        listeners,
        "_forward_keymaster_unlock",
        lambda context: forwarded.append(context.event_data["entity_id"]),
    )

    for entity_id in ("lock.other_front_door", "lock.linked_front_door"):
        listeners._handle_keymaster_event(
            hass=cast(Any, hass),
            config_entry=cast(Any, config_entry),
            event=cast(
                Any,
                SimpleNamespace(
                    data={
                        "entity_id": entity_id,
                        "lockname": "Front Door",
                        "state": "unlocked",
                        "code_slot_num": 21,
                        "code_slot_name": "Guest",
                    }
                ),
            ),
            coordinator=coordinator,
            start_slot=20,
            max_events=4,
        )

    assert forwarded == ["lock.linked_front_door"]


def test_listener_binding_includes_native_empty_slot_text() -> None:
    """Cleared name/PIN entities stay subscribed; unavailable ones do not."""
    statuses = {
        "text.code_slots:20.name": CapabilityStatus.UNKNOWN_STATE,
        "text.code_slots:20.pin": CapabilityStatus.UNAVAILABLE,
        "switch.code_slots:20.enabled": CapabilityStatus.READY,
    }
    current = {
        key: CapabilityResolution(
            build_capability_identity("km-entry", key, generation=4),
            status,
            f"{key.split('.', maxsplit=1)[0]}.entity_{index}",
        )
        for index, (key, status) in enumerate(statuses.items())
    }
    lifecycle = SimpleNamespace(generation=4, current=current)

    binding = keymaster_feedback_listener._verified_listener_binding(lifecycle, 4)

    assert binding is not None
    assert binding[2] == ["switch.entity_2", "text.entity_0"]
