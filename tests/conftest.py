# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Shared pytest fixtures for Rental Control integration tests."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import time
import inspect
import json
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest.mock import MagicMock

from aiohttp import hdrs
from aiohttp.client_reqrep import ClientResponse
from aiohttp.client_reqrep import RequestInfo
from aiohttp.helpers import TimerNoop
from aioresponses import aioresponses
import aioresponses.core as aioresponses_core
from multidict import CIMultiDict
from multidict import CIMultiDictProxy
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.rental_control.const import CONF_CLEANING_WINDOW
from custom_components.rental_control.const import DEFAULT_CLEANING_WINDOW
from custom_components.rental_control.const import DOMAIN
from custom_components.rental_control.coordinator_helpers import adoption_gate
from custom_components.rental_control.coordinator_helpers import allocation_failure
from custom_components.rental_control.coordinator_helpers import unreadable_slots

from tests.fixtures import calendar_data

if TYPE_CHECKING:
    from homeassistant.core import CALLBACK_TYPE
    from homeassistant.core import HomeAssistant


def _aioresponses_build_response_aiohttp313(  # noqa: PLR0913
    self,
    url,
    method=hdrs.METH_GET,
    request_headers=None,
    status=200,
    body="",
    content_type="application/json",
    payload=None,
    headers=None,
    response_class=None,
    reason=None,
):
    """Build a mock ClientResponse compatible with aiohttp >= 3.13.

    aiohttp 3.13 added a required ``stream_writer`` keyword-only
    argument to ``ClientResponse.__init__``.  This replacement for
    ``aioresponses.core.RequestMatch._build_response`` injects the
    extra argument so that ``aioresponses``-based coordinator tests
    pass without modification.
    """
    if response_class is None:
        response_class = ClientResponse
    if payload is not None:
        body = json.dumps(payload)
    if not isinstance(body, bytes):
        body = str.encode(body)
    if request_headers is None:
        request_headers = {}
    loop = MagicMock()
    loop.get_debug.return_value = True
    kwargs: dict[str, Any] = {}
    kwargs["request_info"] = RequestInfo(
        url=url,
        method=method,
        headers=CIMultiDictProxy(CIMultiDict(**request_headers)),
        real_url=url,
    )
    kwargs["writer"] = None
    kwargs["continue100"] = None
    kwargs["timer"] = TimerNoop()
    kwargs["traces"] = []
    kwargs["loop"] = loop
    kwargs["session"] = None
    kwargs["stream_writer"] = MagicMock(output_size=0)

    _headers = CIMultiDict({hdrs.CONTENT_TYPE: content_type})
    if headers:
        _headers.update(headers)
    raw_headers = self._build_raw_headers(_headers)
    resp = response_class(method, url, **kwargs)

    for header in _headers.getall(hdrs.SET_COOKIE, ()):
        resp.cookies.load(header)

    resp._headers = _headers
    resp._raw_headers = raw_headers
    resp.status = status
    resp.reason = reason
    resp.content = aioresponses_core.stream_reader_factory(loop)
    resp.content.feed_data(body)
    resp.content.feed_eof()
    return resp


def _patch_aioresponses_for_aiohttp_313() -> None:
    """Apply aioresponses patch when running with aiohttp >= 3.13."""
    if "stream_writer" not in inspect.signature(ClientResponse).parameters:
        return  # pragma: no cover
    if (
        "stream_writer"
        in inspect.signature(aioresponses_core.RequestMatch._build_response).parameters
    ):
        return  # pragma: no cover
    aioresponses_core.RequestMatch._build_response = (  # type: ignore[method-assign]
        _aioresponses_build_response_aiohttp313
    )


_patch_aioresponses_for_aiohttp_313()

_TESTS_ROOT = Path(__file__).parent


def pytest_collection_modifyitems(
    config: pytest.Config,  # noqa: ARG001
    items: list[pytest.Item],
) -> None:
    """Auto-apply 'unit' or 'integration' markers based on test path."""
    for item in items:
        try:
            rel = item.path.relative_to(_TESTS_ROOT)
        except ValueError:
            continue
        parts = rel.parts
        if parts and parts[0] == "unit":
            item.add_marker(pytest.mark.unit)
        elif parts and parts[0] == "integration":
            item.add_marker(pytest.mark.integration)


@pytest.fixture(autouse=True)
def _reset_module_level_reporting():
    """Clear cross-cycle reporting throttles held in module globals.

    Both the adoption gate and the allocation failure reporter keep
    their throttle state in module-level dicts, so a test that leaves
    an entry recorded changes what a later test observes.
    """
    adoption_gate.reset_reporting()
    allocation_failure.reset_reporting()
    unreadable_slots.reset_reporting()
    yield
    adoption_gate.reset_reporting()
    allocation_failure.reset_reporting()
    unreadable_slots.reset_reporting()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Start a Home Assistant instance for every test.

    pytest-homeassistant enables custom integrations by default, but
    ``enable_custom_integrations`` still depends on ``hass``. Some unit
    tests rely on a running instance without requesting it (for
    example, formatting a translated ``ServiceNotFound`` needs
    ``async_get_hass``), so keep requesting it for all tests.
    """
    yield


@pytest.fixture(autouse=True)
def _prepare_protected_registry_storage(hass: HomeAssistant) -> Iterator[None]:
    """Provide an isolated, existing HA storage directory to integration tests."""
    storage_dir = Path(hass.config.path(".storage"))
    if not storage_dir.exists():
        storage_dir.mkdir(parents=True)
    if storage_dir.is_symlink() or not storage_dir.is_dir():
        yield
        return

    tracked_names = {
        "rental_control.code_registry",
        "rental_control.code_registry_protection",
        "rental_control.code_registry.io_lock",
    }
    preexisting = {name for name in tracked_names if (storage_dir / name).exists()}
    try:
        yield
    finally:
        if not storage_dir.is_symlink() and storage_dir.is_dir():
            for name in tracked_names - preexisting:
                (storage_dir / name).unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _cancel_checkin_timers(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancel lingering timers on CheckinTrackingSensor after each test.

    Tests create sensors via helper functions that bypass the HA
    entity platform, so ``async_will_remove_from_hass`` is never
    called during teardown. This leaves ``async_track_point_in_time``
    handles active, which the pytest-homeassistant plugin flags
    as errors.

    This fixture wraps ``async_track_point_in_time`` to accumulate
    every unsub handle created during the test, then cancels them
    all in teardown.  This catches timers leaked when tests invoke
    callbacks directly (setting ``_unsub_timer = None``) without
    the real timer firing.

    The import and ``hass`` dependency are deferred: the wrapper is
    installed only when ``hass`` is already in the test's fixture
    list, so unrelated tests pay no import or instantiation cost.
    """
    if "hass" not in request.fixturenames:
        yield
        return

    from homeassistant.helpers.event import async_track_point_in_time as _real_track

    unsubs: list[CALLBACK_TYPE] = []

    def _tracking_track(*args: Any, **kwargs: Any) -> CALLBACK_TYPE:
        """Wrap async_track_point_in_time to record the handle."""
        unsub = _real_track(*args, **kwargs)
        unsubs.append(unsub)
        return unsub

    monkeypatch.setattr(
        "custom_components.rental_control.sensors.checkinsensor"
        ".async_track_point_in_time",
        _tracking_track,
    )

    # Resolve hass so pytest tears us down before HA shutdown.
    request.getfixturevalue("hass")

    yield

    for unsub in unsubs:
        unsub()


@pytest.fixture
def fake_verified_keymaster() -> Iterator[None]:
    """Read and write mocked Keymaster slots through a fake verified route.

    Request this from scenario tests that exercise reconciliation without
    standing up a Keymaster config entry and entity registry.
    """
    from tests.verified_route_fake import fake_verified_reads
    from tests.verified_route_fake import fake_verified_route

    with fake_verified_reads(), fake_verified_route():
        yield


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return a mock config entry with minimal configuration.

    Returns:
        MockConfigEntry: Mock configuration entry for testing.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="Test Rental",
        version=10,
        unique_id="test-unique-id",
        data={
            "name": "Test Rental",
            "url": "https://example.com/calendar.ics",
            "timezone": "America/New_York",
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 10,
            "max_events": 3,
            "days": 90,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": False,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
        },
        options={
            "refresh_frequency": 5,
        },
        entry_id="test_entry_id",
    )


@pytest.fixture
def mock_config_entry_full() -> MockConfigEntry:
    """Return a mock config entry with complete configuration.

    Returns:
        MockConfigEntry: Mock configuration entry with all options.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="Complete Rental",
        version=10,
        unique_id="test-full-unique-id",
        data={
            "name": "Complete Rental",
            "url": "https://example.com/calendar.ics",
            "verify_ssl": True,
        },
        options={
            "refresh_frequency": 15,
            "max_events": 5,
            "days": 365,
            "checkin": "16:00",
            "checkout": "11:00",
            "code_generation": "date_based",
            "code_length": 4,
            "start_slot": 10,
            "event_prefix": "Rental",
            "timezone": "America/New_York",
            "ignore_non_reserved": True,
            "should_update_code": True,
            "honor_event_times": False,
        },
        entry_id="test_entry_full_id",
    )


@pytest.fixture
def mock_aiohttp_session() -> Iterator[aioresponses]:
    """Return a mock aiohttp session for testing HTTP requests.

    Yields:
        aioresponses: Mock aiohttp client session context manager.
    """
    with aioresponses() as mock_session:
        yield mock_session


@pytest.fixture
async def setup_integration(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Set up the Rental Control integration with a mock config entry.

    Args:
        hass: Home Assistant instance.
        mock_config_entry: Mock configuration entry.

    Returns:
        MockConfigEntry: The configured mock entry.
    """
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_config_entry


@pytest.fixture
def valid_ics_calendar() -> str:
    """Return a valid ICS calendar string for testing.

    Returns:
        str: Valid Airbnb-format ICS calendar with 2 events.
    """
    return calendar_data.AIRBNB_ICS_CALENDAR


@pytest.fixture
def mock_calendar_url(mock_aiohttp_session: aioresponses) -> aioresponses:
    """Mock calendar URL responses using aioresponses.

    Args:
        mock_aiohttp_session: aioresponses mock session.

    Returns:
        aioresponses: Configured mock session for calendar URL.
    """
    mock_aiohttp_session.get(
        "https://example.com/calendar.ics",
        status=200,
        body=calendar_data.AIRBNB_ICS_CALENDAR,
    )
    return mock_aiohttp_session


@pytest.fixture
def mock_checkin_coordinator(
    hass: HomeAssistant,
) -> MagicMock:
    """Return a mock coordinator for checkin sensor tests.

    The coordinator has configurable event data, lockname, start_slot,
    max_events, checkin/checkout times, and unique_id. Event data
    defaults to an empty list.

    Args:
        hass: Home Assistant instance.

    Returns:
        MagicMock: Mock coordinator with sensible defaults.
    """
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.data = []
    coordinator.last_update_success = True
    coordinator.lockname = None
    coordinator.keymaster_runtime_enabled = True
    coordinator.monitored_locknames = frozenset()
    coordinator.start_slot = 10
    coordinator.max_events = 3
    coordinator.checkin = time(16, 0)
    coordinator.checkout = time(11, 0)
    coordinator.event_prefix = ""
    coordinator.event_overrides = None
    coordinator.unique_id = "test-checkin-unique-id"
    coordinator.name = "Test Rental"
    coordinator.device_info = {
        "identifiers": {(DOMAIN, "test-checkin-unique-id")},
        "name": "Test Rental",
        "sw_version": "0.0.0",
    }
    return coordinator


@pytest.fixture
def mock_checkin_config_entry() -> MockConfigEntry:
    """Return a mock config entry with cleaning window in options.

    Returns:
        MockConfigEntry: Mock configuration entry for checkin testing.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="Test Rental",
        version=10,
        unique_id="test-checkin-unique-id",
        data={
            "name": "Test Rental",
            "url": "https://example.com/calendar.ics",
            "timezone": "America/New_York",
            "checkin": "16:00",
            "checkout": "11:00",
            "start_slot": 10,
            "max_events": 3,
            "days": 90,
            "verify_ssl": True,
            "ignore_non_reserved": False,
            "honor_event_times": False,
            "code_buffer_before": 0,
            "code_buffer_after": 0,
        },
        options={
            "refresh_frequency": 5,
            CONF_CLEANING_WINDOW: DEFAULT_CLEANING_WINDOW,
        },
        entry_id="test_checkin_entry_id",
    )
