# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Verified Keymaster association choices for config and repair flows."""

from __future__ import annotations

from collections import Counter

from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import SelectOptionDict

from ..const import ASSOCIATION_CHOICE_LOCKLESS
from ..const import ASSOCIATION_CHOICE_NO_CHANGE
from ..const import LOCK_MANAGER
from ..helpers import configured_lock_entry

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.


def keymaster_entry_select_options(hass: HomeAssistant) -> list[SelectOptionDict]:
    """Label Keymaster entries by title while keeping entry IDs as values."""
    entries = sorted(
        hass.config_entries.async_entries(LOCK_MANAGER),
        key=lambda item: (item.title.casefold(), item.entry_id),
    )
    title_counts = Counter(entry.title.casefold() for entry in entries)
    options: list[SelectOptionDict] = []
    for entry in entries:
        if not entry.title:
            label = entry.entry_id
        elif title_counts[entry.title.casefold()] > 1:
            label = f"{entry.title} ({entry.entry_id[-6:]})"
        else:
            label = entry.title
        options.append(SelectOptionDict(value=entry.entry_id, label=label))
    return options


def legacy_keymaster_entry_id(
    hass: HomeAssistant, legacy_lock_selection: object
) -> str | None:
    """Return the only enabled Keymaster entry matching a legacy lockname.

    This is a form default only; the submitted selection is still validated
    by the full association transaction path.
    """
    lockname = configured_lock_entry(legacy_lock_selection)
    if lockname is None:
        return None
    matches = [
        entry
        for entry in hass.config_entries.async_entries(LOCK_MANAGER)
        if entry.data.get("lockname") == lockname
    ]
    if len(matches) != 1 or matches[0].disabled_by is not None:
        return None
    return matches[0].entry_id


def association_choice_options(
    hass: HomeAssistant, *, include_no_change: bool, extra_choice: str | None = None
) -> list[SelectOptionDict]:
    """Build association choices; translations override the fallback labels."""
    options: list[SelectOptionDict] = []
    if include_no_change:
        options.append(
            SelectOptionDict(
                value=ASSOCIATION_CHOICE_NO_CHANGE,
                label="No change / leave unresolved",
            )
        )
    options.append(
        SelectOptionDict(
            value=ASSOCIATION_CHOICE_LOCKLESS,
            label="Explicitly lockless (calendar only)",
        )
    )
    options.extend(keymaster_entry_select_options(hass))
    if isinstance(extra_choice, str) and extra_choice not in {
        option["value"] for option in options
    }:
        options.append(SelectOptionDict(value=extra_choice, label=extra_choice))
    return options
