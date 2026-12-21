# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for reporting allocator cycles withheld from an entry."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from homeassistant.helpers import issue_registry as ir
import pytest

from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers import withheld_cycles

ENTRY = "entry-a"
DETAIL = "owner_transition_unauthorized: adoption_conflict (record 1234abcd, slot 7)"


def _withheld(detail: str | None = DETAIL) -> SimpleNamespace:
    """Return a cycle result withheld with the given detail."""
    return SimpleNamespace(blocked_reason="protective_unknown", blocked_detail=detail)


async def test_withheld_adoption_is_logged_and_raised_once_read(
    hass: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A fully read entry withheld twice gets a Repair naming the reason."""
    allocator = SimpleNamespace(_pending_adoption={ENTRY})
    issues = ir.async_get(hass)
    issue_id = withheld_cycles.issue_id(ENTRY)
    caplog.set_level(logging.DEBUG)

    withheld_cycles.report(hass, allocator, ENTRY, _withheld(), {6})
    withheld_cycles.report(hass, allocator, ENTRY, _withheld(), frozenset())
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    withheld_cycles.report(hass, allocator, ENTRY, _withheld(), frozenset())
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders is not None
    assert issue.translation_placeholders["reason"] == f"protective_unknown: {DETAIL}"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and DETAIL in warnings[0].getMessage()
    assert allocator._blocked_cycle_reports[ENTRY][:2] == ("protective_unknown", DETAIL)

    withheld_cycles.report(
        hass, allocator, ENTRY, SimpleNamespace(blocked_reason=None), frozenset()
    )
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert ENTRY not in allocator._blocked_cycle_reports


async def test_withheld_cycle_without_pending_adoption_raises_no_repair(
    hass: Any,
) -> None:
    """Only a withheld adoption raises the Repair; other withholds just log."""
    allocator = SimpleNamespace(_pending_adoption=set())
    for _ in range(3):
        withheld_cycles.report(hass, allocator, ENTRY, _withheld(None), frozenset())

    assert not ir.async_get(hass).issues
