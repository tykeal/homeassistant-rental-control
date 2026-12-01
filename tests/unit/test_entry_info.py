# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Check how allocator notices name a lock tracked by its Keymaster entry ID."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.rental_control.allocator.entry_info import describe_owner
from custom_components.rental_control.allocator.entry_info import describe_slot
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.const import LOCK_MANAGER


def _hass() -> SimpleNamespace:
    """Return a hass double holding one RC entry and one Keymaster entry."""
    entries = {
        "rc": SimpleNamespace(domain=DOMAIN, title="Lake House"),
        "km-front": SimpleNamespace(domain=LOCK_MANAGER, title="Front Door"),
    }
    return SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=entries.get))


@pytest.mark.parametrize(
    ("lock_key", "shown"),
    [
        ("km-front", "Front Door"),
        ("km-removed", "km-removed"),
        ("front_door", "front_door"),
        ("rc", "rc"),
    ],
)
def test_describe_slot_names_the_lock(lock_key: str, shown: str) -> None:
    """An ID key shows the Keymaster title; anything else shows the key."""
    hass = _hass()

    assert describe_slot(hass, "rc", lock_key, 3) == f"Lake House on {shown} slot 3"
    owner = SimpleNamespace(entry_id="rc", lockname=lock_key, slot=3)
    assert describe_owner(hass, owner) == f"Lake House on {shown} slot 3"
