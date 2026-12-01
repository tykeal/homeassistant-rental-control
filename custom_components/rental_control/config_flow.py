# SPDX-FileCopyrightText: 2021 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Config flow for Rental Control integration."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.const import CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.util import dt
import probatio

from . import update_listener
from .config_flow_helpers import schemas as _schemas
from .config_flow_helpers.association import apply_lock_choice
from .config_flow_helpers.models import ConfigFormContext
from .config_flow_helpers.models import FlowTransitionRequest
from .config_flow_helpers.steps import start_config_flow as _helper_start_config_flow
from .config_flow_helpers.validation import (
    normalize_lock_entry as _helper_normalize_lock_entry,
)
from .const import ASSOCIATION_CHOICE_LOCKLESS
from .const import CONF_ASSOCIATION_ENTRY_CHOICE
from .const import CONF_ASSOCIATION_GENERATION
from .const import CONF_ASSOCIATION_MODE
from .const import CONF_ASSOCIATION_TRANSACTION_ID
from .const import CONF_CHECKIN
from .const import CONF_CHECKOUT
from .const import CONF_CODE_BUFFER_AFTER
from .const import CONF_CODE_BUFFER_BEFORE
from .const import CONF_DATE_ONLY
from .const import CONF_DAYS
from .const import CONF_EVENT_PREFIX
from .const import CONF_HONOR_EVENT_TIMES
from .const import CONF_IGNORE_NON_RESERVED
from .const import CONF_LOCK_ENTRY
from .const import CONF_MAX_EVENTS
from .const import CONF_MAX_NAME_LENGTH
from .const import CONF_PENDING_KEYMASTER_ENTRY_ID
from .const import CONF_REFRESH_FREQUENCY
from .const import CONF_SHOULD_UPDATE_CODE
from .const import CONF_TIMEZONE
from .const import CONF_TRIM_NAMES
from .const import CONF_VERIFIED_KEYMASTER_ENTRY_ID
from .const import COORDINATOR
from .const import DEFAULT_CHECKIN
from .const import DEFAULT_CHECKOUT
from .const import DEFAULT_CODE_BUFFER_AFTER
from .const import DEFAULT_CODE_BUFFER_BEFORE
from .const import DEFAULT_DATE_ONLY
from .const import DEFAULT_DAYS
from .const import DEFAULT_EVENT_PREFIX
from .const import DEFAULT_HONOR_EVENT_TIMES
from .const import DEFAULT_MAX_EVENTS
from .const import DEFAULT_MAX_NAME_LENGTH
from .const import DEFAULT_REFRESH_FREQUENCY
from .const import DEFAULT_SHOULD_UPDATE_CODE
from .const import DEFAULT_TRIM_NAMES
from .const import DOMAIN
from .const import LOCK_MANAGER
from .helpers import get_entry_data
from .util import gen_uuid

# aislop-ignore-file ai-slop/hallucinated-import -- Provided by Home Assistant runtime.

sorted_tz = _schemas.SORTED_TZ
_available_lock_managers = _schemas.available_lock_managers
_code_generators = _schemas.code_generators
_generator_convert = _schemas.generator_convert
_lock_entry_convert = _schemas.lock_entry_convert


class RentalControlFlowHandler(  # type: ignore[call-arg]
    config_entries.ConfigFlow, domain=DOMAIN
):
    """Handle the config flow for Rental Control."""

    VERSION = 11

    DEFAULTS = {
        CONF_CHECKIN: DEFAULT_CHECKIN,
        CONF_CHECKOUT: DEFAULT_CHECKOUT,
        CONF_DATE_ONLY: DEFAULT_DATE_ONLY,
        CONF_DAYS: DEFAULT_DAYS,
        CONF_IGNORE_NON_RESERVED: True,
        CONF_EVENT_PREFIX: DEFAULT_EVENT_PREFIX,
        CONF_MAX_EVENTS: DEFAULT_MAX_EVENTS,
        CONF_REFRESH_FREQUENCY: DEFAULT_REFRESH_FREQUENCY,
        CONF_SHOULD_UPDATE_CODE: DEFAULT_SHOULD_UPDATE_CODE,
        CONF_HONOR_EVENT_TIMES: DEFAULT_HONOR_EVENT_TIMES,
        CONF_TRIM_NAMES: DEFAULT_TRIM_NAMES,
        CONF_MAX_NAME_LENGTH: DEFAULT_MAX_NAME_LENGTH,
        CONF_CODE_BUFFER_BEFORE: DEFAULT_CODE_BUFFER_BEFORE,
        CONF_CODE_BUFFER_AFTER: DEFAULT_CODE_BUFFER_AFTER,
        CONF_TIMEZONE: str(dt.DEFAULT_TIME_ZONE),
        CONF_VERIFY_SSL: True,
    }

    def __init__(self):
        """Set up the RentalControlFlowHandler."""
        self.created = str(dt.now())

    async def _get_unique_id(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Generate the unique_id."""
        existing_entry = await self.async_set_unique_id(
            gen_uuid(self.created), raise_on_progress=True
        )
        if existing_entry:
            return {CONF_NAME: "same_name"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        """Handle the initial step."""
        return await _start_config_flow(
            self,
            "user",
            user_input[CONF_NAME] if user_input else None,
            user_input,
            self.DEFAULTS,
            validated_input_handler=_handle_create_lock_choice,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> Any:
        """Link the Options Flow."""
        return RentalControlOptionsFlow()


class RentalControlOptionsFlow(config_entries.OptionsFlow):
    """Options flow for Rental Control."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> Any:
        """Handle a flow initialized by the user."""
        flow_data: dict[str, Any] | None = None
        if self.config_entry.data:
            flow_data = dict(self.config_entry.data)
        if user_input is not None:
            user_input = dict(user_input)
            for key in (
                CONF_ASSOCIATION_MODE,
                CONF_ASSOCIATION_GENERATION,
                CONF_ASSOCIATION_TRANSACTION_ID,
                CONF_VERIFIED_KEYMASTER_ENTRY_ID,
            ):
                user_input.pop(key, None)
        return await _start_config_flow(
            self,
            "init",
            "",
            user_input,
            flow_data,
            self.config_entry.entry_id,
            validated_input_handler=_handle_association_selection,
        )


def _normalize_lock_entry(value: Any) -> str:
    """Normalize cleared lock entry values to '(none)'."""
    return _helper_normalize_lock_entry(value)


def _get_schema(
    hass: HomeAssistant,
    user_input: dict[str, Any] | None,
    default_dict: dict[str, Any] | None,
    entry_id: str | None = None,
) -> probatio.Schema:
    """Get a schema using the default_dict as a backup."""
    return _schemas.build_config_schema(hass, user_input, default_dict, entry_id)


def _show_config_form(
    cls: Any,
    context: ConfigFormContext | str | None = None,
    *legacy: Any,
    **kwargs: Any,
) -> Any:
    """Show the configuration form to edit data."""
    form_context = _coerce_form_context(context, legacy, kwargs)
    return cls.async_show_form(
        step_id=form_context.step_id,
        data_schema=_get_schema(
            cls.hass,
            form_context.user_input,
            form_context.defaults,
            form_context.entry_id,
        ),
        errors=form_context.errors,
        description_placeholders=form_context.description_placeholders,
    )


def _coerce_form_context(
    context: ConfigFormContext | str | None,
    legacy: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> ConfigFormContext:
    """Coerce grouped or legacy form arguments into context."""
    if isinstance(context, ConfigFormContext):
        return context

    if context is None:
        context = kwargs["step_id"]
        user_input = kwargs.get("user_input")
        errors = kwargs["errors"]
        placeholders = kwargs["description_placeholders"]
        defaults = kwargs.get("defaults")
        entry_id = kwargs.get("entry_id")
    else:
        user_input = kwargs.get("user_input", legacy[0] if len(legacy) > 0 else None)
        errors = kwargs.get("errors", legacy[1] if len(legacy) > 1 else {})
        placeholders = kwargs.get(
            "description_placeholders", legacy[2] if len(legacy) > 2 else {}
        )
        defaults = kwargs.get("defaults", legacy[3] if len(legacy) > 3 else None)
        entry_id = kwargs.get("entry_id", legacy[4] if len(legacy) > 4 else None)

    return ConfigFormContext(
        step_id=str(context),
        user_input=user_input,
        errors=errors,
        description_placeholders=placeholders,
        defaults=defaults,
        entry_id=entry_id,
    )


async def _start_config_flow(
    cls: Any,
    step_id: str,
    title: Any,
    user_input: dict[str, Any] | None,
    defaults: dict[str, Any] | None = None,
    entry_id: str | None = None,
    *,
    validated_input_handler: Any = None,
) -> Any:
    """Start a config flow."""
    return await _helper_start_config_flow(
        FlowTransitionRequest(
            flow=cls,
            step_id=step_id,
            title=title,
            user_input=user_input,
            defaults=defaults,
            entry_id=entry_id,
            form_renderer=_show_config_form,
            validated_input_handler=validated_input_handler,
        )
    )


async def _handle_create_lock_choice(
    flow: Any, user_input: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Store a new entry's lock choice for its first load to link.

    The protected registry cannot be written for an entry that does not
    exist yet, so the chosen Keymaster entry is kept as a pending link with
    its lock-name copy. Calendar-only stores nothing.
    """
    submitted = dict(user_input)
    submitted.pop(CONF_LOCK_ENTRY, None)
    submitted.pop(CONF_PENDING_KEYMASTER_ENTRY_ID, None)
    choice = submitted.pop(CONF_ASSOCIATION_ENTRY_CHOICE, ASSOCIATION_CHOICE_LOCKLESS)
    if choice == ASSOCIATION_CHOICE_LOCKLESS:
        return submitted, {}
    candidate = (
        flow.hass.config_entries.async_get_entry(choice)
        if isinstance(choice, str)
        else None
    )
    if candidate is None or candidate.domain != LOCK_MANAGER:
        return user_input, {CONF_ASSOCIATION_ENTRY_CHOICE: "invalid_association"}
    if candidate.disabled_by is not None:
        return user_input, {"base": "keymaster_entry_disabled"}
    lockname = candidate.data.get("lockname")
    if not isinstance(lockname, str) or not lockname.strip():
        return user_input, {CONF_ASSOCIATION_ENTRY_CHOICE: "invalid_association"}
    submitted[CONF_PENDING_KEYMASTER_ENTRY_ID] = choice
    submitted[CONF_LOCK_ENTRY] = lockname
    return submitted, {}


async def _handle_association_selection(
    flow: Any, user_input: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Apply the lock choice only after all ordinary options validate.

    A committed lock change writes entry data before the Options save
    does. The loaded entry waits for that save to rebind, so the reload
    cannot drop the other submitted options.
    """
    entry_data = get_entry_data(flow.hass, flow.config_entry.entry_id)
    coordinator = entry_data.get(COORDINATOR) if entry_data else None
    if coordinator is not None:
        coordinator.lock_link_options_pending = True
    result = await apply_lock_choice(flow, user_input)
    if result.errors and coordinator is not None:
        coordinator.lock_link_options_pending = False
        await update_listener(flow.hass, flow.config_entry)
    return result.user_input, result.errors
