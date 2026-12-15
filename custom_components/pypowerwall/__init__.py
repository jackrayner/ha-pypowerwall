"""The pypowerwall integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from pypowerwall.helpers import validate_battery_dispatch

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DETAILS,
    ATTR_DURATION_SECONDS,
    ATTR_POWER_WATTS,
    ATTR_PUBLIC_KEY,
    CLOUD_CONN_TYPES,
    CONF_CONN_TYPE,
    CONN_TYPE_TEDAPI_V1R,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_CLOUD,
    DOMAIN,
    MAX_DISPATCH_POWER_WATTS,
    SERVICE_CANCEL_MAX_BACKUP,
    SERVICE_DISPATCH_BATTERY_POWER,
    SERVICE_LIST_AUTHORIZED_CLIENTS,
    SERVICE_REMOVE_AUTHORIZED_CLIENT,
    SERVICE_RESUME_BATTERY_OPERATION,
    SERVICE_SCHEDULE_MAX_BACKUP,
)
from .coordinator import PowerwallDataUpdateCoordinator, async_connect_powerwall

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.BUTTON,
]

type PypowerwallConfigEntry = ConfigEntry[PowerwallDataUpdateCoordinator]

_TARGET_FIELD = {vol.Optional(ATTR_CONFIG_ENTRY_ID): vol.Any(None, str)}

SCHEDULE_MAX_BACKUP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DURATION_SECONDS, default=7200): vol.All(
            vol.Coerce(int), vol.Range(min=1)
        ),
        **_TARGET_FIELD,
    }
)
TARGET_ONLY_SCHEMA = vol.Schema(_TARGET_FIELD)
LIST_AUTHORIZED_CLIENTS_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_DETAILS, default=False): bool, **_TARGET_FIELD}
)
# Removal runs without a confirmation step, so a fingerprint prefix must be long enough
# that a typo can't match some other key by chance.
MIN_PUBLIC_KEY_LENGTH = 8
REMOVE_AUTHORIZED_CLIENT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_PUBLIC_KEY): vol.All(
            str, vol.Strip, vol.Length(min=MIN_PUBLIC_KEY_LENGTH)
        ),
        **_TARGET_FIELD,
    }
)

V1R_SERVICES = (
    SERVICE_SCHEDULE_MAX_BACKUP,
    SERVICE_CANCEL_MAX_BACKUP,
    SERVICE_DISPATCH_BATTERY_POWER,
    SERVICE_RESUME_BATTERY_OPERATION,
    SERVICE_LIST_AUTHORIZED_CLIENTS,
    SERVICE_REMOVE_AUTHORIZED_CLIENT,
)


def _validate_dispatch(data: dict) -> dict:
    """Accept whole-second durations from Home Assistant number helpers."""
    power = data[ATTR_POWER_WATTS]
    duration = data[ATTR_DURATION_SECONDS]
    if isinstance(duration, float) and duration.is_integer():
        duration = int(duration)
    try:
        validate_battery_dispatch(power, duration)
    except ValueError as exc:
        raise vol.Invalid(str(exc)) from exc
    if abs(power) > MAX_DISPATCH_POWER_WATTS:
        limit = MAX_DISPATCH_POWER_WATTS
        raise vol.Invalid(f"power_watts must be between -{limit} and {limit}")
    data[ATTR_DURATION_SECONDS] = duration
    return data


DISPATCH_BATTERY_POWER_SCHEMA = vol.Schema(
    vol.All(
        {
            vol.Required(ATTR_POWER_WATTS): object,
            vol.Required(ATTR_DURATION_SECONDS): object,
            **_TARGET_FIELD,
        },
        _validate_dispatch,
    )
)


async def async_setup_entry(hass: HomeAssistant, entry: PypowerwallConfigEntry) -> bool:
    """Set up pypowerwall from a config entry."""
    pw = await async_connect_powerwall(hass, entry.data[CONF_CONN_TYPE], entry.data)

    default_scan_interval = (
        DEFAULT_SCAN_INTERVAL_CLOUD
        if entry.data[CONF_CONN_TYPE] in CLOUD_CONN_TYPES
        else DEFAULT_SCAN_INTERVAL
    )
    scan_interval = entry.options.get("scan_interval", default_scan_interval)
    coordinator = PowerwallDataUpdateCoordinator(hass, entry, pw, scan_interval)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if entry.data[CONF_CONN_TYPE] == CONN_TYPE_TEDAPI_V1R:
        _async_track_v1r_entry(hass, entry)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: PypowerwallConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: PypowerwallConfigEntry) -> None:
    """Reload the entry when its options change (e.g. scan interval)."""
    await hass.config_entries.async_reload(entry.entry_id)


def _v1r_entries(hass: HomeAssistant) -> dict[str, PypowerwallConfigEntry]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("v1r_entries", {})


def _async_track_v1r_entry(hass: HomeAssistant, entry: PypowerwallConfigEntry) -> None:
    """Track a loaded v1r entry, registering the v1r services with the first one.

    The max-backup, battery-dispatch and authorized-client actions are momentary,
    so they're services rather than entities, and they need v1r LAN mode -- pypowerwall
    no-ops (logs an error, returns None) outside it, and CONN_TYPE_TEDAPI_V1R is
    the only connection type that enables it (see
    coordinator.build_powerwall_kwargs()). Services are domain-scoped, so they're
    registered once while any v1r entry is loaded and each call resolves its
    target entry at call time (see _resolve_v1r_coordinator()).
    """
    entries = _v1r_entries(hass)
    if not entries:
        _async_register_v1r_services(hass)
    entries[entry.entry_id] = entry

    def _untrack() -> None:
        entries.pop(entry.entry_id, None)
        if not entries:
            for service in V1R_SERVICES:
                hass.services.async_remove(DOMAIN, service)

    entry.async_on_unload(_untrack)


def _resolve_v1r_coordinator(
    hass: HomeAssistant, call: ServiceCall
) -> PowerwallDataUpdateCoordinator:
    """Return the targeted v1r entry's coordinator, or the sole one if none is given."""
    entries = _v1r_entries(hass)
    # The UI sends an empty string when the optional selector is cleared.
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID) or None
    if entry_id is None:
        if len(entries) != 1:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="target_required",
            )
        return next(iter(entries.values())).runtime_data
    if (entry := entries.get(entry_id)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_target",
        )
    return entry.runtime_data


async def _async_battery_command(
    hass: HomeAssistant,
    call: ServiceCall,
    command: Callable[[Any], dict | None],
    invalid_input_errors: tuple[type[Exception], ...] = (),
) -> ServiceResponse:
    coordinator = _resolve_v1r_coordinator(hass, call)
    try:
        result = await hass.async_add_executor_job(command, coordinator.pw)
    except invalid_input_errors as exc:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="battery_dispatch_invalid",
            translation_placeholders={"error": str(exc)},
        ) from exc
    except Exception as exc:
        _LOGGER.exception("Powerwall action %s failed", call.service)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="battery_dispatch_failed",
        ) from exc
    if result is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="battery_dispatch_failed",
        )
    await coordinator.async_request_refresh()
    return result


def _async_register_v1r_services(hass: HomeAssistant) -> None:
    async def _schedule_max_backup(call: ServiceCall) -> None:
        coordinator = _resolve_v1r_coordinator(hass, call)
        await hass.async_add_executor_job(
            coordinator.pw.schedule_max_backup, call.data[ATTR_DURATION_SECONDS]
        )
        await coordinator.async_request_refresh()

    async def _cancel_max_backup(call: ServiceCall) -> None:
        coordinator = _resolve_v1r_coordinator(hass, call)
        await hass.async_add_executor_job(coordinator.pw.cancel_max_backup)
        await coordinator.async_request_refresh()

    async def _dispatch_battery_power(call: ServiceCall) -> ServiceResponse:
        power = call.data[ATTR_POWER_WATTS]
        duration = call.data[ATTR_DURATION_SECONDS]
        # pypowerwall raises ValueError for invalid input before any I/O.
        return await _async_battery_command(
            hass,
            call,
            lambda pw: pw.dispatch_battery_power(power, duration),
            invalid_input_errors=(ValueError,),
        )

    async def _resume_battery_operation(call: ServiceCall) -> ServiceResponse:
        return await _async_battery_command(
            hass, call, lambda pw: pw.resume_battery_operation()
        )

    async def _list_authorized_clients(call: ServiceCall) -> ServiceResponse:
        coordinator = _resolve_v1r_coordinator(hass, call)
        details = call.data[ATTR_DETAILS]
        try:
            result = await hass.async_add_executor_job(
                lambda: coordinator.pw.authorized_clients(details=details, force=True)
            )
        except Exception as exc:
            _LOGGER.exception("Powerwall action %s failed", call.service)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authorized_clients_failed",
            ) from exc
        if result is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authorized_clients_failed",
            )
        return result

    async def _remove_authorized_client(call: ServiceCall) -> None:
        coordinator = _resolve_v1r_coordinator(hass, call)
        public_key = call.data[ATTR_PUBLIC_KEY]
        try:
            # allow_current_key stays False: removing the key the integration signs
            # with would lock it out of the gateway until the key is re-paired.
            removed = await hass.async_add_executor_job(
                coordinator.pw.remove_authorized_client, public_key
            )
        except ValueError as exc:
            # pypowerwall raises ValueError for an undecodable key before any I/O.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="authorized_client_invalid",
                translation_placeholders={"error": str(exc)},
            ) from exc
        except Exception as exc:
            _LOGGER.exception("Powerwall action %s failed", call.service)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authorized_client_remove_failed",
            ) from exc
        if not removed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authorized_client_remove_failed",
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_AUTHORIZED_CLIENTS,
        _list_authorized_clients,
        schema=LIST_AUTHORIZED_CLIENTS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_AUTHORIZED_CLIENT,
        _remove_authorized_client,
        schema=REMOVE_AUTHORIZED_CLIENT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SCHEDULE_MAX_BACKUP,
        _schedule_max_backup,
        schema=SCHEDULE_MAX_BACKUP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL_MAX_BACKUP, _cancel_max_backup, schema=TARGET_ONLY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISPATCH_BATTERY_POWER,
        _dispatch_battery_power,
        schema=DISPATCH_BATTERY_POWER_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESUME_BATTERY_OPERATION,
        _resume_battery_operation,
        schema=TARGET_ONLY_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
