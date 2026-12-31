# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""End-to-end coverage for amended stays on adopted slots (issue #867).

An adopted mapping is written from the lock itself, so it holds the
lock's programmed window and no calendar UID. When the booking's dates
change upstream before the lock is reprogrammed, the lock still shows
the old window. These tests drive the coordinator through calendar
parsing, reservation building, the physical remap and ghost
construction, then plan the cycle, and check that the amended stay
keeps its slot, has its dates reprogrammed, and leaves no ghost behind
that could evict another guest.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util
from icalendar import Calendar
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.coordinator import RentalControlCoordinator
from custom_components.rental_control.reconciliation import ActionKind
from custom_components.rental_control.reconciliation import ManagedSlot
from custom_components.rental_control.reconciliation import SlotStatus
from custom_components.rental_control.reconciliation import compute_desired_plan

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOCK = "test_lock"
_OLD_START = datetime(2026, 8, 10, 16, tzinfo=dt_util.UTC)
_OLD_END = datetime(2026, 8, 14, 11, tzinfo=dt_util.UTC)
_NEW_START = _OLD_START - timedelta(days=1)
_NEW_END = _OLD_END
_PEER_START = datetime(2026, 8, 20, 16, tzinfo=dt_util.UTC)
_PEER_END = datetime(2026, 8, 24, 11, tzinfo=dt_util.UTC)
_PARSE_FROM = datetime(2026, 8, 1, tzinfo=dt_util.UTC)
_PARSE_TO = datetime(2026, 12, 31, tzinfo=dt_util.UTC)

_AIRBNB_URL = "https://example.com/calendar.ics"
_BOOKING_URL = "https://ical.booking.com/v1/export?t=abc123"

_NAMED = {
    "url": _AIRBNB_URL,
    "summary": "Reserved: Smith",
    "uid": "smith-stay@pms.example",
    "peer_summary": "Reserved: Jones",
    "peer_uid": "jones-stay@pms.example",
}
_ANONYMOUS = {
    "url": _BOOKING_URL,
    "summary": "CLOSED - Not available",
    "uid": "7654321@booking.com",
    "peer_summary": "CLOSED - Not available",
    "peer_uid": "8765432@booking.com",
}


def _entry(url: str, timezone: str = "UTC") -> MockConfigEntry:
    """Return a lock-backed entry managing slots 6 and 7."""
    return MockConfigEntry(
        domain="rental_control",
        title="Amended Rental",
        version=10,
        unique_id="amended-rental",
        data={
            "name": "Amended Rental",
            "url": url,
            "timezone": timezone,
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 6,
            "max_events": 2,
            "days": 365,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": True,
            "keymaster_entry_id": _LOCK,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
        },
        entry_id="amended_entry",
    )


def _ics(
    feed: dict[str, str],
    start: datetime,
    end: datetime,
    target_tzid: str | None = None,
) -> Calendar:
    """Return the feed with the target stay at *start*..*end* and a peer."""
    events = (
        (feed["summary"], feed["uid"], start, end),
        (feed["peer_summary"], feed["peer_uid"], _PEER_START, _PEER_END),
    )
    body = ""
    for index, (summary, uid, event_start, event_end) in enumerate(events):
        if index == 0 and target_tzid is not None:
            dtstart = (
                f"DTSTART;TZID={target_tzid}:"
                f"{event_start.strftime('%Y%m%dT%H%M%S')}\r\n"
            )
            dtend = (
                f"DTEND;TZID={target_tzid}:{event_end.strftime('%Y%m%dT%H%M%S')}\r\n"
            )
        else:
            dtstart = f"DTSTART:{event_start.strftime('%Y%m%dT%H%M%SZ')}\r\n"
            dtend = f"DTEND:{event_end.strftime('%Y%m%dT%H%M%SZ')}\r\n"
        body += (
            "BEGIN:VEVENT\r\n"
            f"{dtstart}"
            f"{dtend}"
            f"UID:{uid}\r\n"
            f"SUMMARY:{summary}\r\n"
            "END:VEVENT\r\n"
        )
    return Calendar.from_ical(
        f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n{body}"
        "END:VCALENDAR\r\n"
    )


def _program_slot(
    hass: HomeAssistant,
    slot: int,
    name: str,
    pin: str,
    start: datetime,
    end: datetime,
) -> None:
    """Set the Keymaster entity states for one programmed slot."""
    base = f"{_LOCK}_code_slot_{slot}"
    hass.states.async_set(f"text.{base}_name", name)
    hass.states.async_set(f"text.{base}_pin", pin)
    hass.states.async_set(f"switch.{base}_enabled", "on")
    hass.states.async_set(f"switch.{base}_use_date_range_limits", "on")
    hass.states.async_set(f"datetime.{base}_date_range_start", start.isoformat())
    hass.states.async_set(f"datetime.{base}_date_range_end", end.isoformat())


async def _prepare(
    hass: HomeAssistant,
    feed: dict[str, str],
    preloaded: bool,
    *,
    calendar_timezone: str = "UTC",
    target_tzid: str | None = None,
    old_start: datetime = _OLD_START,
    old_end: datetime = _OLD_END,
    new_start: datetime = _NEW_START,
    new_end: datetime = _NEW_END,
) -> tuple[RentalControlCoordinator, list[Any], list[Any], str, str]:
    """Program the lock from the original feed, then amend the target stay.

    With *preloaded* the slots are adopted on an earlier refresh that saw
    an empty calendar, so the amended refresh starts from adopted mappings
    already in the Store rather than adopting them itself.

    Returns the coordinator, the prepared reservations, the observed slots
    and the target and peer reservations' display names.
    """
    entry = _entry(feed["url"], calendar_timezone)
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)

    original = await coordinator._ical_parser(
        _ics(feed, old_start, old_end, target_tzid), _PARSE_FROM, _PARSE_TO
    )
    by_uid = {event.uid: event for event in original}
    target_name = coordinator._build_reservations([by_uid[feed["uid"]]])[
        0
    ].display_slot_name
    peer_name = coordinator._build_reservations([by_uid[feed["peer_uid"]]])[
        0
    ].display_slot_name
    _program_slot(
        hass,
        6,
        target_name,
        "1357",
        old_start.astimezone(dt_util.UTC),
        old_end.astimezone(dt_util.UTC),
    )
    _program_slot(hass, 7, peer_name, "2468", _PEER_START, _PEER_END)

    if preloaded:
        coordinator._prepare_reservations_for_adoption(
            [], coordinator._observe_managed_slots()
        )
        assert sorted(coordinator._slot_mappings["mappings"]) == [
            "adopted.amended_entry.slot6",
            "adopted.amended_entry.slot7",
        ]

    amended = await coordinator._ical_parser(
        _ics(feed, new_start, new_end, target_tzid), _PARSE_FROM, _PARSE_TO
    )
    observed = coordinator._observe_managed_slots()
    reservations = coordinator._prepare_reservations_for_adoption(amended, observed)
    return coordinator, reservations, observed, target_name, peer_name


@pytest.mark.usefixtures("fake_verified_keymaster")
@pytest.mark.parametrize("preloaded", [False, True], ids=["adopting", "preloaded"])
@pytest.mark.parametrize("feed", [_NAMED, _ANONYMOUS], ids=["named", "anonymous"])
async def test_amended_adopted_stay_is_rekeyed_without_a_ghost(
    hass: HomeAssistant, feed: dict[str, str], preloaded: bool
) -> None:
    """The adopted mapping follows the amended stay instead of ghosting.

    Before the fix the remap demanded that the lock's window already equal
    the amended window, so the adopted mapping survived under its old key
    and became a ghost holding slot 6 alongside the live amended stay. An
    adopted mapping already in the Store never reached the remap at all.
    """
    coordinator, reservations, observed, target_name, _peer = await _prepare(
        hass, feed, preloaded
    )

    ghosts = [res for res in reservations if res.missing_count > 0]
    assert ghosts == []
    target = next(res for res in reservations if res.display_slot_name == target_name)
    assert (target.start, target.end) == (_NEW_START, _NEW_END)
    mappings = coordinator._slot_mappings["mappings"]
    assert mappings[target.identity_key]["slot"] == 6
    assert not any(key.startswith("adopted.") for key in mappings)

    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=observed,
        max_events=2,
        plan_id="amended-867",
        generated_at=_PARSE_FROM,
        entry_id="amended_entry",
        lockname=_LOCK,
        start_slot=6,
    )

    assert plan.selected[target.identity_key] == 6
    assert plan.overflow == {}
    assert not [action for action in plan.actions if action.kind is ActionKind.CLEAR]
    reprogram = [action for action in plan.actions if action.slot == 6]
    assert [action.kind for action in reprogram] in (
        [ActionKind.UPDATE_TIMES],
        [ActionKind.SET],
    )
    assert reprogram[0].identity_key == target.identity_key
    assert [action for action in plan.actions if action.slot == 7] == []


@pytest.mark.usefixtures("fake_verified_keymaster")
async def test_tzid_time_correction_updates_existing_slot_without_reissue(
    hass: HomeAssistant,
) -> None:
    """A timezone-corrected amendment retains the slot and existing PIN."""
    eastern = ZoneInfo("America/New_York")
    old_start = datetime(2026, 8, 10, 12, tzinfo=eastern)
    old_end = datetime(2026, 8, 14, 11, tzinfo=eastern)
    new_start = datetime(2026, 8, 9, 11, tzinfo=eastern)
    feed = {
        "url": _AIRBNB_URL,
        "summary": "Reservation Synthetic Guest",
        "uid": "synthetic-stay@example.invalid",
        "peer_summary": "Reservation Synthetic Peer",
        "peer_uid": "synthetic-peer@example.invalid",
    }

    coordinator, reservations, observed, target_name, _peer_name = await _prepare(
        hass,
        feed,
        preloaded=True,
        calendar_timezone="Pacific/Honolulu",
        target_tzid="America/New_York",
        old_start=old_start,
        old_end=old_end,
        new_start=new_start,
        new_end=old_end,
    )
    target = next(res for res in reservations if res.display_slot_name == target_name)
    assert target.start == new_start.astimezone(dt_util.UTC)
    assert target.end == old_end.astimezone(dt_util.UTC)

    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=observed,
        max_events=2,
        plan_id="tzid-952",
        generated_at=_PARSE_FROM,
        entry_id="amended_entry",
        lockname=_LOCK,
        start_slot=6,
    )

    assert plan.selected[target.identity_key] == 6
    target_actions = [action for action in plan.actions if action.slot == 6]
    assert [action.kind for action in target_actions] == [ActionKind.UPDATE_TIMES]
    assert target_actions[0].identity_key == target.identity_key


@pytest.mark.usefixtures("fake_verified_keymaster")
async def test_fall_back_fold_stay_remains_plannable(hass: HomeAssistant) -> None:
    """A UTC stay through the repeated local hour is ordered by its instants."""
    entry = _entry(_AIRBNB_URL, "America/New_York")
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)
    calendar = Calendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART:20261101T054500Z\r\n"
        "DTEND:20261101T061500Z\r\n"
        "UID:synthetic-fall-back@example.invalid\r\n"
        "SUMMARY:Reservation Synthetic Guest\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    events = await coordinator._ical_parser(
        calendar,
        datetime(2026, 10, 31, tzinfo=dt_util.UTC),
        datetime(2026, 11, 2, tzinfo=dt_util.UTC),
    )
    assert len(events) == 1
    reservations = coordinator._build_reservations(events)
    assert len(reservations) == 1
    target = reservations[0]
    assert target.start.astimezone(dt_util.UTC) == datetime(
        2026, 11, 1, 5, 45, tzinfo=dt_util.UTC
    )
    assert target.end.astimezone(dt_util.UTC) == datetime(
        2026, 11, 1, 6, 15, tzinfo=dt_util.UTC
    )

    _program_slot(
        hass,
        6,
        target.display_slot_name,
        target.slot_code or "1357",
        target.start.astimezone(dt_util.UTC),
        target.end.astimezone(dt_util.UTC),
    )
    _program_slot(hass, 7, "", "", _PEER_START, _PEER_END)
    observed = coordinator._observe_managed_slots()
    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=observed,
        max_events=2,
        plan_id="dst-fold-952",
        generated_at=_PARSE_FROM,
        entry_id="amended_entry",
        lockname=_LOCK,
        start_slot=6,
    )

    assert plan.selected[target.identity_key] == 6
    assert not [action for action in plan.actions if action.slot == 6]


async def test_fall_back_capacity_selects_earliest_instant(
    hass: HomeAssistant,
) -> None:
    """Capacity ranking uses UTC order when local wall times repeat."""
    entry = _entry(_AIRBNB_URL, "America/New_York")
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)
    calendar = Calendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART:20261101T061500Z\r\nDTEND:20261101T070000Z\r\n"
        "UID:synthetic-later@example.invalid\r\n"
        "SUMMARY:Reservation Later Guest\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART:20261101T054500Z\r\nDTEND:20261101T055900Z\r\n"
        "UID:synthetic-earlier@example.invalid\r\n"
        "SUMMARY:Reservation Earlier Guest\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    events = await coordinator._ical_parser(
        calendar,
        datetime(2026, 10, 31, tzinfo=dt_util.UTC),
        datetime(2026, 11, 2, tzinfo=dt_util.UTC),
    )
    reservations = coordinator._build_reservations(events)
    earlier = next(res for res in reservations if "Earlier" in res.summary)
    later = next(res for res in reservations if "Later" in res.summary)
    slot = ManagedSlot(
        slot=6,
        managed=True,
        status=SlotStatus.FREE,
        actual_code_present=False,
    )

    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=[slot],
        max_events=1,
        plan_id="dst-fold-capacity-952",
        generated_at=_PARSE_FROM,
        entry_id=entry.entry_id,
        lockname=_LOCK,
        start_slot=6,
    )

    assert plan.selected == {earlier.identity_key: 6}
    assert plan.overflow == {later.identity_key: "capacity"}


@pytest.mark.usefixtures("fake_verified_keymaster")
async def test_timezone_fix_rekeys_existing_calendar_mapping(
    hass: HomeAssistant,
) -> None:
    """A non-overlapping corrected window keeps its UID-owned Keymaster slot."""
    from custom_components.rental_control.reconciliation import (
        make_reservation_fingerprint,
    )

    entry = _entry(_AIRBNB_URL, "Pacific/Honolulu")
    entry.add_to_hass(hass)
    coordinator = RentalControlCoordinator(hass, entry)
    summary = "Reservation Synthetic Guest"
    uid = "synthetic-timezone-fix@example.invalid"
    wrong_start = datetime(2026, 11, 22, 16, tzinfo=ZoneInfo("Pacific/Honolulu"))
    wrong_end = datetime(2026, 11, 22, 18, tzinfo=ZoneInfo("Pacific/Honolulu"))
    old_key = make_reservation_fingerprint(
        entry.entry_id, "Synthetic Guest", wrong_start, wrong_end
    )
    coordinator._slot_mappings = {
        "schema_version": 1,
        "entry_id": entry.entry_id,
        "mappings": {
            old_key: {
                "slot": 6,
                "status": "cache",
                "identity": {
                    "identity_key": old_key,
                    "summary": "Synthetic Guest",
                    "slot_name": "Synthetic Guest",
                    "start": wrong_start.isoformat(),
                    "end": wrong_end.isoformat(),
                    "uid_aliases": [uid],
                    "booking_aliases": [],
                },
                "last_observed_actual": {
                    "start_state": wrong_start.isoformat(),
                    "end_state": wrong_end.isoformat(),
                    "name_state": "Synthetic Guest",
                    "has_code": True,
                    "use_date_range": True,
                    "enabled": True,
                },
            }
        },
        "blocked_slots": {},
    }
    assert coordinator.event_overrides is not None
    coordinator.event_overrides.load_persisted_mappings(
        coordinator._slot_mappings["mappings"]
    )
    _program_slot(hass, 6, "Synthetic Guest", "1357", wrong_start, wrong_end)
    _program_slot(hass, 7, "", "", _PEER_START, _PEER_END)
    observed = coordinator._observe_managed_slots()
    calendar = Calendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART;TZID=America/New_York:20261122T160000\r\n"
        "DTEND;TZID=America/New_York:20261122T180000\r\n"
        f"UID:{uid}\r\nSUMMARY:{summary}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    events = await coordinator._ical_parser(
        calendar,
        datetime(2026, 11, 1, tzinfo=dt_util.UTC),
        datetime(2026, 12, 1, tzinfo=dt_util.UTC),
    )

    reservations = coordinator._prepare_reservations_for_adoption(events, observed)
    assert len(reservations) == 1
    target = reservations[0]
    assert target.start == datetime(
        2026, 11, 22, 11, tzinfo=ZoneInfo("Pacific/Honolulu")
    )
    assert target.identity_key != old_key
    assert coordinator._slot_mappings["mappings"][target.identity_key]["slot"] == 6
    assert old_key not in coordinator._slot_mappings["mappings"]

    plan = compute_desired_plan(
        reservations=reservations,
        managed_slots=observed,
        max_events=2,
        plan_id="legacy-timezone-952",
        generated_at=_PARSE_FROM,
        entry_id=entry.entry_id,
        lockname=_LOCK,
        start_slot=6,
    )
    target_actions = [action for action in plan.actions if action.slot == 6]
    assert plan.selected[target.identity_key] == 6
    assert [action.kind for action in target_actions] == [ActionKind.UPDATE_TIMES]
    assert target_actions[0].identity_key == target.identity_key
