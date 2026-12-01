# SPDX-FileCopyrightText: 2021 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Constants for Rental Control."""

# Base component constants
NAME = "Rental Control"
DOMAIN = "rental_control"
DOMAIN_DATA = f"{DOMAIN}_DATA"
VERSION = "0.0.0"
LOCK_MANAGER = "keymaster"
# Lock selector value meaning "no Keymaster lock"
LOCK_ENTRY_NONE = "(none)"

ISSUE_URL = "https://github.com/tykeal/homeassistant-rental-control/issues"

# In seconds; argument to asyncio.timeout
REQUEST_TIMEOUT = 60

# Seconds to wait before first calendar refresh on startup when
# refresh_frequency is 0 (avoids overlapping refresh calls)
STARTUP_REFRESH_DELAY = 10

# Number of days in the past to keep calendar events before filtering
EVENT_AGE_THRESHOLD_DAYS = 30

# Time conversion constants for ETA calculations
SECONDS_PER_HOUR = 3600
SECONDS_PER_MINUTE = 60

# Icons
ICON = "mdi:account-key"
MAP_ICON = "mdi:map-search"

# hass.data attributes
ALLOCATOR = "allocator"
COORDINATOR = "coordinator"
UNSUB_LISTENERS = "unsub_listeners"
CHECKIN_SENSOR = "checkin_sensor"
KEYMASTER_MONITORING_SWITCH = "keymaster_monitoring_switch"
EARLY_CHECKOUT_EXPIRY_SWITCH = "early_checkout_expiry_switch"

# Platforms
CALENDAR = "calendar"
SENSOR = "sensor"
SWITCH = "switch"
PLATFORMS = [CALENDAR, SENSOR, SWITCH]

# Events
EVENT_RENTAL_CONTROL_CHECKIN = "rental_control_checkin"
EVENT_RENTAL_CONTROL_CHECKOUT = "rental_control_checkout"
EVENT_RENTAL_CONTROL_CLEAR_CODE = "rental_control_clear_code"
EVENT_RENTAL_CONTROL_REFRESH = "rental_control_refresh"
EVENT_RENTAL_CONTROL_SET_CODE = "rental_control_set_code"

# Event data constants
ATTR_NOTIFICATION_SOURCE = "notification_source"

# Attributes
ATTR_CODE_SLOT = "code_slot"
ATTR_NAME = "rental_control_name"
ATTR_SLOT_NAME = "slot_name"

# Config
CONF_BOOKINGS_ONLY_FEED = "bookings_only_feed"
CONF_CHECKIN = "checkin"
CONF_CHECKOUT = "checkout"
CONF_CLEANING_WINDOW = "cleaning_window"
CONF_CODE_GENERATION = "code_generation"
CONF_CODE_LENGTH = "code_length"
CONF_CREATION_DATETIME = "creation_datetime"
CONF_DATE_ONLY = "date_only"
CONF_DAYS = "days"
CONF_ENABLE_KEYMASTER_EVENT_DIAGNOSTICS = "enable_keymaster_event_diagnostics"
CONF_EVENT_PREFIX = "event_prefix"
CONF_EXCLUDED_SLOTS = "excluded_slots"
CONF_GENERATE = "generate_package"
CONF_IGNORE_NON_RESERVED = "ignore_non_reserved"
CONF_LOCK_ENTRY = "keymaster_entry_id"
CONF_VERIFIED_KEYMASTER_ENTRY_ID = "verified_keymaster_entry_id"
CONF_PENDING_KEYMASTER_ENTRY_ID = "pending_keymaster_entry_id"
CONF_ASSOCIATION_GENERATION = "association_generation"
CONF_ASSOCIATION_TRANSACTION_ID = "association_transaction_id"
CONF_ASSOCIATION_MODE = "association_mode"
CONF_ASSOCIATION_ENTRY_CHOICE = "association_keymaster_entry_choice"
CONF_ASSOCIATION_ATTEST_SAME_LOCK = "association_attest_same_original_lock"
ASSOCIATION_CHOICE_NO_CHANGE = "no_change"
ASSOCIATION_CHOICE_LOCKLESS = "explicit_lockless"
PROTECTED_REGISTRY_STORE = "protected_registry_store"
CONF_MAX_EVENTS = "max_events"
CONF_MAX_MISSES = "max_misses"
CONF_PATH = "packages_path"
CONF_REFRESH_FREQUENCY = "refresh_frequency"
CONF_HONOR_EVENT_TIMES = "honor_event_times"
CONF_SHOULD_UPDATE_CODE = "should_update_code"
CONF_START_SLOT = "start_slot"
CONF_TIMEZONE = "timezone"

# Defaults
DEFAULT_CHECKIN = "16:00"
DEFAULT_CHECKOUT = "11:00"
DEFAULT_CLEANING_WINDOW = 6.0
DEFAULT_CODE_GENERATION = "date_based"
DEFAULT_CODE_LENGTH = 4
DEFAULT_DATE_ONLY = False
DEFAULT_DAYS = 365
DEFAULT_EVENT_PREFIX = ""
DEFAULT_ENABLE_KEYMASTER_EVENT_DIAGNOSTICS = False
DEFAULT_GENERATE = True
DEFAULT_MAX_EVENTS = 5
DEFAULT_MAX_MISSES = 2
DEFAULT_NAME = DOMAIN
DEFAULT_PATH = "packages/rental_control"
DEFAULT_REFRESH_FREQUENCY = 2
DEFAULT_HONOR_EVENT_TIMES = False
DEFAULT_SHOULD_UPDATE_CODE = True
DEFAULT_MAX_RETRY_CYCLES = 3
DEFAULT_START_SLOT = 10
DEFAULT_TRIM_NAMES = False
DEFAULT_MAX_NAME_LENGTH = 16
MIN_NAME_LENGTH = 4

CONF_TRIM_NAMES = "trim_names"
CONF_MAX_NAME_LENGTH = "max_name_length"

CONF_CODE_BUFFER_BEFORE = "code_buffer_before"
CONF_CODE_BUFFER_AFTER = "code_buffer_after"
DEFAULT_CODE_BUFFER_BEFORE = 0
DEFAULT_CODE_BUFFER_AFTER = 0

CODE_GENERATOR_LAST_FOUR = "last_four"

CODE_GENERATORS = [
    {"type": "date_based", "description": "Start/End Date"},
    {"type": "static_random", "description": "Static Random"},
    {"type": CODE_GENERATOR_LAST_FOUR, "description": "Last 4 Phone Digits"},
]

STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
Version: {VERSION}
This is a custom integration!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""

CHECKIN_STATE_NO_RESERVATION = "no_reservation"
CHECKIN_STATE_AWAITING = "awaiting_checkin"
CHECKIN_STATE_CHECKED_IN = "checked_in"
CHECKIN_STATE_CHECKED_OUT = "checked_out"

# Early checkout grace period in minutes
EARLY_CHECKOUT_GRACE_MINUTES = 15

# Store constants
STORE_CODE_REGISTRY_KEY = "rental_control.code_registry"
CODE_REGISTRY_SCHEMA_VERSION = 1
STORE_SLOT_MAPPINGS_KEY = "rental_control.slot_mappings"
# Home Assistant Store envelope version. It stays at 1 because Store
# raises on a version change without a migrate hook; the payload's own
# ``schema_version`` is migrated by ``store_sync.normalize_loaded_store``.
STORE_FILE_VERSION = 1
# Version 2 records each lockless identity's ``issued_origin`` (#855).
STORE_SCHEMA_VERSION = 2
# Allocation origins the per-entry store may record for an issued code.
ISSUED_ORIGINS = frozenset({"preferred", "collision_resolved"})

# Slot status string constants (mirror SlotStatus enum values)
SLOT_STATUS_OCCUPIED = "occupied"
SLOT_STATUS_PENDING_SET = "pending_set"
SLOT_STATUS_PENDING_CLEAR = "pending_clear"
SLOT_STATUS_BLOCKED = "blocked"

# Operation kind constants
OPERATION_KIND_SET = "set"
OPERATION_KIND_CLEAR = "clear"
