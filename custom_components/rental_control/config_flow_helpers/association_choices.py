# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Keymaster lock choices for the config, options and repair flows."""

from __future__ import annotations

from collections import Counter

from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import SelectOptionDict
from homeassistant.util import slugify

from ..const import ASSOCIATION_CHOICE_DECIDE_LATER
from ..const import ASSOCIATION_CHOICE_LOCKLESS
from ..const import LOCK_MANAGER
from ..helpers import configured_lock_slug

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.


def keymaster_entry_select_options(hass: HomeAssistant) -> list[SelectOptionDict]:
    """Label Keymaster entries by title while keeping entry IDs as values.

    Titles that differ only by case get the end of the entry ID appended,
    and a disabled entry says so.
    """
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
        if entry.disabled_by is not None:
            label = f"{label} (disabled)"
        options.append(SelectOptionDict(value=entry.entry_id, label=label))
    return options


def legacy_keymaster_entry_id(
    hass: HomeAssistant, legacy_lock_selection: object
) -> str | None:
    """Return the only enabled Keymaster entry matching a legacy lock name.

    Names are compared by slug, the form the v4.0.3 runtime used to address
    the lock. Disabled entries still count toward ambiguity. This is a form
    default only; the submission is still classified on its own.
    """
    slug = configured_lock_slug(legacy_lock_selection)
    if slug is None:
        return None
    matches = [
        entry
        for entry in hass.config_entries.async_entries(LOCK_MANAGER)
        if isinstance(entry.data.get("lockname"), str)
        and slugify(entry.data["lockname"]) == slug
    ]
    if len(matches) != 1 or matches[0].disabled_by is not None:
        return None
    return matches[0].entry_id


def association_choice_options(
    hass: HomeAssistant,
    *,
    include_decide_later: bool,
    current_target: str | None = None,
    current_label: str | None = None,
) -> list[SelectOptionDict]:
    """Build the lock choices; translations override the fallback labels.

    A current target that no longer exists is still listed, marked removed,
    so saving the form unchanged keeps it (FR-006a).
    """
    options = [
        SelectOptionDict(
            value=ASSOCIATION_CHOICE_LOCKLESS, label="No lock / calendar only"
        )
    ]
    if include_decide_later:
        options.append(
            SelectOptionDict(
                value=ASSOCIATION_CHOICE_DECIDE_LATER,
                label="Decide later (door codes paused)",
            )
        )
    options.extend(keymaster_entry_select_options(hass))
    if isinstance(current_target, str) and current_target not in {
        option["value"] for option in options
    }:
        options.append(
            SelectOptionDict(
                value=current_target,
                label=f"{current_label or current_target} (removed)",
            )
        )
    return options
