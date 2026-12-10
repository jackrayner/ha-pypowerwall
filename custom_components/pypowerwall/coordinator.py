"""Data update coordinator for the pypowerwall integration."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

import pypowerwall

from .cloud_energy import CloudEnergyError, fetch_lifetime_energy
from .const import (
    AUTH_CACHE_FILENAMES,
    CLOUD_CONN_TYPES,
    CLOUD_ENERGY_REFRESH_INTERVAL,
    CLOUD_ENERGY_RETRY_INTERVAL,
    CLOUD_ENERGY_TIMEOUT,
    CLOUD_RECONNECT_INTERVAL,
    CONF_AUTHPATH,
    CONF_CONN_TYPE,
    CONF_GW_PWD,
    CONF_RSA_KEY_PATH,
    CONF_SITEID,
    CONF_WIFI_HOST,
    CONN_TYPE_CLOUD,
    CONN_TYPE_FLEETAPI,
    CONN_TYPE_HYBRID,
    CONN_TYPE_LOCAL,
    CONN_TYPE_TEDAPI,
    CONN_TYPE_TEDAPI_V1R,
    DOMAIN,
    GRID_SETTINGS_CONN_TYPES,
    POWERWALL_REQUEST_TIMEOUT,
    SITE_INFO_INTERVAL,
    TARIFF_CONN_TYPES,
)

_LOGGER = logging.getLogger(__name__)


# The gateway stores "no limit" on the site meter as this many kW (negative for export).
SITE_METER_NO_LIMIT_KW = 1_000_000_000


@dataclass(frozen=True)
class SiteInfo:
    """The site's grid limits and nominal power from /api/site_info, in kW.

    A limit of None with its *_reported flag set means the site has no limit.
    """

    import_limit: float | None = None
    export_limit: float | None = None
    import_limit_reported: bool = False
    export_limit_reported: bool = False
    nominal_power: float | None = None


@dataclass
class PowerwallData:
    """A snapshot of Powerwall metrics for one poll cycle."""

    site_name: str | None = None
    version: str | None = None
    din: str | None = None
    uptime: str | None = None
    grid_status: str | None = None
    grid_connected: bool | None = None
    battery_level: float | None = None
    battery_level_app: float | None = None
    battery_reserve: float | None = None
    battery_mode: str | None = None
    grid_charging: bool | None = None
    grid_export: str | None = None
    backup_time_remaining: float | None = None
    grid_power: float | None = None
    solar_power: float | None = None
    battery_power: float | None = None
    battery_energy_imported: float | None = None
    battery_energy_exported: float | None = None
    grid_energy_imported: float | None = None
    grid_energy_exported: float | None = None
    solar_energy_exported: float | None = None
    home_energy_imported: float | None = None
    home_power: float | None = None
    battery_available_charge_power: float | None = None
    battery_available_discharge_power: float | None = None
    temps: dict[str, float] = field(default_factory=dict)
    fans: dict[str, dict[str, float | None]] = field(default_factory=dict)
    strings: dict[str, dict[str, dict[str, float | None]]] = field(default_factory=dict)
    alerts: list[str] = field(default_factory=list)
    tariff_name: str | None = None
    tariff_utility: str | None = None
    tariff_code: str | None = None
    tariff_currency: str | None = None
    site_info: SiteInfo | None = None


FAN_SIGNALS = ("PCH_FanSpeed_A", "PCH_FanSpeed_B", "PCH_FanDuty_A", "PCH_FanDuty_B")
STRING_SIGNALS = {
    "power": "PVAC_PVMeasuredPower",
    "current": "PVAC_PVCurrent",
    "voltage": "PVAC_PVMeasuredVoltage",
}


def _extract_strings(vitals: dict | None) -> dict[str, dict[str, dict[str, float | None]]]:
    """Read per-inverter solar strings from the same vitals used by pw.strings()."""
    strings: dict[str, dict[str, dict[str, float | None]]] = {}
    if not isinstance(vitals, dict):
        return strings
    for device, block in vitals.items():
        if not device.startswith("PVAC--") or not isinstance(block, dict):
            continue
        for string in "ABCDEF":
            readings = {
                metric: block[f"{signal}_{string}"]
                for metric, signal in STRING_SIGNALS.items()
                if f"{signal}_{string}" in block
            }
            if readings:
                strings.setdefault(device, {})[string] = readings
    return strings


def _extract_fans(vitals: dict | None) -> dict[str, dict[str, float | None]]:
    """Pick the Powerwall 3 inverter fan signals out of vitals().

    Only TEDAPI-backed modes on Powerwall 3 populate these (TEPINV blocks); every
    other backend returns None or blocks without the keys, yielding {}.
    """
    fans: dict[str, dict[str, float | None]] = {}
    if not isinstance(vitals, dict):
        return fans
    for device, block in vitals.items():
        if not device.startswith("TEPINV--") or not isinstance(block, dict):
            continue
        signals = {name: block.get(name) for name in FAN_SIGNALS}
        if any(value is not None for value in signals.values()):
            fans[device] = signals
    return fans


def _sum_pod_power(vitals: dict | None, signal: str) -> float | None:
    """Sum one POD_available_* signal over the TEPOD blocks of vitals(), in W.

    Read here rather than from /api/system_status, whose instantaneous_max_* report 0
    when no battery supplies a value (Powerwall 3 leaves them null), so a real 0
    couldn't be told apart. Only a total over every block counts, never a partial one.
    """
    if not isinstance(vitals, dict):
        return None
    values = [
        block.get(signal)
        for device, block in vitals.items()
        if device.startswith("TEPOD--") and isinstance(block, dict)
    ]
    if not values or not all(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
        for value in values
    ):
        return None
    return float(sum(values))


def _safe_round(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def _wh_to_kwh(value: float | None) -> float | None:
    # Only fed the gateway's lifetime counters. pypowerwall reports them as 0 when it
    # has no reading, and a total_increasing sensor that drops to 0 is a meter reset
    # to Home Assistant: it counts the whole lifetime again when the real value returns.
    if value is None or value <= 0:
        return None
    return value / 1000


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _site_limit_kw(value: object, sign: int) -> float | None:
    if not _is_number(value):
        return None
    limit = sign * value
    if limit >= SITE_METER_NO_LIMIT_KW:
        return None
    # A bound on the wrong side of zero leaves no room in that direction.
    return round(max(0.0, limit), 3)


def _parse_site_info(payload: object) -> SiteInfo | None:
    """The grid limits and nominal power from a poll("/api/site_info") payload."""
    if not isinstance(payload, dict):
        return None
    import_limit = payload.get("max_site_meter_power_kW")
    export_limit = payload.get("min_site_meter_power_kW")
    nominal_power = payload.get("nominal_system_power_kW")
    info = SiteInfo(
        import_limit=_site_limit_kw(import_limit, 1),
        export_limit=_site_limit_kw(export_limit, -1),
        import_limit_reported=_is_number(import_limit),
        export_limit_reported=_is_number(export_limit),
        nominal_power=(
            round(nominal_power, 3) if _is_number(nominal_power) and nominal_power > 0 else None
        ),
    )
    if not (info.import_limit_reported or info.export_limit_reported or info.nominal_power):
        return None
    return info


LIFETIME_ENERGY_FIELDS = (
    "battery_energy_imported",
    "battery_energy_exported",
    "grid_energy_imported",
    "grid_energy_exported",
    "solar_energy_exported",
    "home_energy_imported",
)
COUNTER_JITTER_KWH = 0.01


def _hold_counter_jitter(previous: PowerwallData | None, current: PowerwallData) -> None:
    # The gateway's lifetime counters occasionally step back by a watt-hour between
    # polls. Home Assistant warns on any decrease of a total_increasing sensor and asks
    # for a bug report, so a drop within COUNTER_JITTER_KWH keeps the previous value.
    # Larger drops pass through so a genuine meter reset still reaches Home Assistant.
    if previous is None:
        return
    for name in LIFETIME_ENERGY_FIELDS:
        old, new = getattr(previous, name), getattr(current, name)
        if old is not None and new is not None and 0 < old - new <= COUNTER_JITTER_KWH:
            setattr(current, name, old)


def _fetch_data(pw: pypowerwall.Powerwall, conn_type: str | None = None) -> PowerwallData:
    grid_status = pw.grid_status()
    # verbose=True returns the full /api/meters/aggregates entry for the battery meter
    # (instant_power plus the gateway's own lifetime energy_imported/energy_exported
    # counters in Wh) instead of just the instant_power float -- the same endpoint
    # already backing battery_power, so this is the actual hardware meter reading
    # rather than a client-side power integration, and it's available uniformly
    # across every connection mode (local/TEDAPI/hybrid/cloud/FleetAPI/v1r all
    # synthesize this same aggregates payload).
    battery_meter = pw.battery(verbose=True) or {}
    grid_meter = pw.grid(verbose=True) or {}
    solar_meter = pw.solar(verbose=True) or {}
    home_meter = pw.home(verbose=True) or {}
    vitals = pw.vitals()
    data = PowerwallData(
        site_name=pw.site_name(),
        version=pw.version(),
        din=pw.din(),
        uptime=pw.uptime(),
        grid_status=grid_status,
        grid_connected=grid_status == "UP" if grid_status is not None else None,
        battery_level=_safe_round(pw.level(), 1),
        battery_level_app=_safe_round(pw.level(scale=True), 1),
        battery_reserve=_safe_round(pw.get_reserve(), 1),
        battery_mode=pw.get_mode(),
        backup_time_remaining=_safe_round(pw.get_time_remaining(), 1),
        grid_power=_safe_round(grid_meter.get("instant_power"), 0),
        solar_power=_safe_round(solar_meter.get("instant_power"), 0),
        battery_power=_safe_round(battery_meter.get("instant_power"), 0),
        battery_energy_imported=_safe_round(_wh_to_kwh(battery_meter.get("energy_imported")), 3),
        battery_energy_exported=_safe_round(_wh_to_kwh(battery_meter.get("energy_exported")), 3),
        grid_energy_imported=_safe_round(_wh_to_kwh(grid_meter.get("energy_imported")), 3),
        grid_energy_exported=_safe_round(_wh_to_kwh(grid_meter.get("energy_exported")), 3),
        solar_energy_exported=_safe_round(_wh_to_kwh(solar_meter.get("energy_exported")), 3),
        home_energy_imported=_safe_round(_wh_to_kwh(home_meter.get("energy_imported")), 3),
        home_power=_safe_round(home_meter.get("instant_power"), 0),
        battery_available_charge_power=_safe_round(
            _sum_pod_power(vitals, "POD_available_charge_power"), 0
        ),
        battery_available_discharge_power=_safe_round(
            _sum_pod_power(vitals, "POD_available_dischg_power"), 0
        ),
        temps=pw.temps() or {},
        fans=_extract_fans(vitals),
        strings=_extract_strings(vitals),
        alerts=sorted(pw.alerts() or []),
    )
    # Local and hybrid log an error and return None for these on every poll, so only
    # call them in a mode that can read them (see GRID_SETTINGS_CONN_TYPES).
    if conn_type in GRID_SETTINGS_CONN_TYPES:
        data.grid_charging = pw.get_grid_charging()
        data.grid_export = pw.get_grid_export()
    if conn_type in TARIFF_CONN_TYPES:
        tariff = pw.get_tariff()
        if isinstance(tariff, dict):
            data.tariff_name = tariff.get("name")
            data.tariff_utility = tariff.get("utility")
            data.tariff_code = tariff.get("code")
            data.tariff_currency = tariff.get("currency")
    return data


class PowerwallDataUpdateCoordinator(DataUpdateCoordinator[PowerwallData]):
    """Coordinator that polls a pypowerwall.Powerwall client on an interval."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        pw: pypowerwall.Powerwall,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.pw = pw
        self.conn_type = entry.data[CONF_CONN_TYPE]
        self._last_reconnect = time.monotonic()
        self._cloud_energy: dict[str, float] = {}
        self._next_cloud_energy = 0.0
        self._site_info: SiteInfo | None = None
        self._site_info_read: float | None = None

    async def _async_update_data(self) -> PowerwallData:
        try:
            return await self._async_fetch()
        except UpdateFailed:
            if not await self._async_reconnect_cloud():
                raise
        return await self._async_fetch()

    async def _async_reconnect_cloud(self) -> bool:
        """Replace a Cloud client with one rebuilt from the auth file; True if replaced.

        pypowerwall never re-reads .pypowerwall.auth after connecting, and Tesla
        invalidates a refresh token once it is used. So a client whose refresh token was
        consumed by another client on the same file, or superseded by a re-run of
        `pypowerwall setup`, keeps failing until it is rebuilt from the file. The old
        client is dropped rather than closed: its close_session() logs out, which would
        clear the shared token cache.
        """
        if self.conn_type != CONN_TYPE_CLOUD:
            return False
        if time.monotonic() - self._last_reconnect < CLOUD_RECONNECT_INTERVAL:
            return False
        self._last_reconnect = time.monotonic()
        try:
            self.pw = await async_connect_powerwall(
                self.hass, self.conn_type, self.config_entry.data
            )
        except Exception:  # noqa: BLE001 - keep the original poll failure as the error
            _LOGGER.debug("Reconnecting to Tesla Cloud failed", exc_info=True)
            return False
        _LOGGER.info("Reconnected to Tesla Cloud using the tokens in the auth file")
        return True

    async def _async_fetch(self) -> PowerwallData:
        try:
            data = await self.hass.async_add_executor_job(_fetch_data, self.pw, self.conn_type)
        except Exception as exc:  # noqa: BLE001 - pypowerwall raises plain Exception on failures
            # DEBUG, not ERROR/exception: the coordinator base class already logs a
            # concise ERROR-level message for every UpdateFailed, so this would
            # otherwise double up on ERROR-level noise for routine, expected network
            # hiccups (e.g. a gateway read timeout). exc_info=True keeps the full
            # traceback available at DEBUG for diagnosing a real bug (e.g. an
            # AttributeError from a pypowerwall API change) without normal transient
            # failures spamming the log at ERROR.
            _LOGGER.debug("Error communicating with Powerwall", exc_info=True)
            raise UpdateFailed(f"Error communicating with Powerwall: {exc}") from exc
        if data.din is None:
            raise UpdateFailed("Powerwall did not return a status payload")
        if self.conn_type in CLOUD_CONN_TYPES:
            await self._async_apply_cloud_energy(data)
        _hold_counter_jitter(self.data, data)
        data.site_info = await self._async_site_info()
        return data

    async def _async_apply_cloud_energy(self, data: PowerwallData) -> None:
        """Fill the lifetime counters from Tesla's energy history, refreshed hourly.

        A failed refresh keeps the last totals and never fails the poll. A counter only
        moves forward: Home Assistant reads a drop in a total_increasing sensor as a
        meter reset and would count the whole lifetime again.
        """
        if time.monotonic() >= self._next_cloud_energy:
            try:
                totals = await self.hass.async_add_executor_job(
                    fetch_lifetime_energy, self.pw, CLOUD_ENERGY_TIMEOUT
                )
            except CloudEnergyError as exc:
                _LOGGER.warning("Could not read lifetime energy from Tesla: %s", exc)
                self._next_cloud_energy = time.monotonic() + CLOUD_ENERGY_RETRY_INTERVAL
            else:
                for name, value in totals.items():
                    self._cloud_energy[name] = max(value, self._cloud_energy.get(name, value))
                self._next_cloud_energy = time.monotonic() + CLOUD_ENERGY_REFRESH_INTERVAL
        for name, value in self._cloud_energy.items():
            setattr(data, name, value)

    async def _async_site_info(self) -> SiteInfo | None:
        """Grid limits and nominal power, read at most every SITE_INFO_INTERVAL seconds.

        Every mode answers /api/site_info (TEDAPI from the gateway config, local mode
        from the gateway itself, Cloud and FleetAPI from Tesla's site config). The last
        value is kept between reads, and a failed or empty read keeps it too without
        failing the poll.
        """
        now = time.monotonic()
        last = self._site_info_read
        if last is not None and now - last < SITE_INFO_INTERVAL:
            return self._site_info
        self._site_info_read = now
        try:
            payload = await self.hass.async_add_executor_job(self.pw.poll, "/api/site_info")
        except Exception:  # noqa: BLE001 - pypowerwall raises plain Exception on failures
            _LOGGER.debug("Reading the site info failed", exc_info=True)
            return self._site_info
        info = _parse_site_info(payload)
        if info is not None:
            self._site_info = info
        return self._site_info


def _cloud_auth_email(authpath: str) -> str | None:
    """Return the Tesla account email the Cloud auth file's tokens are stored under.

    The file is keyed by email and pypowerwall only looks the cached token up under the
    email it is given. It reads the email from the file itself only when it auto-selects
    the mode, which an explicit ``cloudmode=True`` bypasses.
    """
    path = os.path.join(os.path.expanduser(authpath), AUTH_CACHE_FILENAMES[CONN_TYPE_CLOUD])
    try:
        with open(path, encoding="utf-8") as f:
            auth = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(auth, dict) and auth:
        return next(iter(auth))
    return None


def build_powerwall_kwargs(conn_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Translate config entry data into pypowerwall.Powerwall() constructor kwargs.

    Each connection type maps to a distinct subset of pypowerwall's constructor
    args; see pypowerwall.Powerwall.__init__ and its module docstring for what
    each of local/TEDAPI/hybrid/v1r/cloud/fleetapi mode actually needs.
    """
    kwargs: dict[str, Any]
    if conn_type == CONN_TYPE_LOCAL:
        kwargs = {
            "host": data[CONF_HOST],
            "email": data[CONF_EMAIL],
            "password": data[CONF_PASSWORD],
        }
    elif conn_type == CONN_TYPE_TEDAPI:
        kwargs = {"host": data[CONF_HOST], "gw_pwd": data[CONF_GW_PWD]}
    elif conn_type == CONN_TYPE_HYBRID:
        kwargs = {
            "host": data[CONF_HOST],
            "email": data[CONF_EMAIL],
            "password": data[CONF_PASSWORD],
            "gw_pwd": data[CONF_GW_PWD],
        }
    elif conn_type == CONN_TYPE_TEDAPI_V1R:
        kwargs = {"host": data[CONF_HOST], "rsa_key_path": data[CONF_RSA_KEY_PATH]}
        if data.get(CONF_GW_PWD):
            kwargs["gw_pwd"] = data[CONF_GW_PWD]
        if data.get(CONF_PASSWORD):
            kwargs["password"] = data[CONF_PASSWORD]
        if data.get(CONF_WIFI_HOST):
            kwargs["wifi_host"] = data[CONF_WIFI_HOST]
    elif conn_type == CONN_TYPE_CLOUD:
        kwargs = {"cloudmode": True, "authpath": data[CONF_AUTHPATH]}
        if email := _cloud_auth_email(data[CONF_AUTHPATH]):
            kwargs["email"] = email
        if data.get(CONF_SITEID):
            kwargs["siteid"] = data[CONF_SITEID]
    elif conn_type == CONN_TYPE_FLEETAPI:
        kwargs = {"fleetapi": True, "cloudmode": True, "authpath": data[CONF_AUTHPATH]}
        if data.get(CONF_SITEID):
            kwargs["siteid"] = data[CONF_SITEID]
    else:
        raise ValueError(f"Unknown pypowerwall connection type: {conn_type}")
    # v1r's wifi_host fallback runs through pypowerwall's failover; without a
    # wifi_host the only thing failover does is retry in FleetAPI/Cloud mode.
    if conn_type != CONN_TYPE_TEDAPI_V1R or not data.get(CONF_WIFI_HOST):
        kwargs["failover"] = False
    kwargs["timeout"] = POWERWALL_REQUEST_TIMEOUT
    return kwargs


async def async_connect_powerwall(
    hass: HomeAssistant, conn_type: str, data: Mapping[str, Any]
) -> pypowerwall.Powerwall:
    """Create and connect a Powerwall client in the executor, raising on failure."""

    def _connect() -> pypowerwall.Powerwall:
        pw = pypowerwall.Powerwall(**build_powerwall_kwargs(conn_type, data))
        if not pw.is_connected():
            hint = ""
            if conn_type in AUTH_CACHE_FILENAMES:
                hint = (
                    f" -- check that {AUTH_CACHE_FILENAMES[conn_type]} exists in the configured"
                    " directory as Home Assistant sees it, that the directory is writable, and"
                    " that the login hasn't expired (re-run `python -m pypowerwall setup`)"
                )
            raise ConfigEntryNotReady(f"Unable to connect to Powerwall ({conn_type} mode){hint}")
        return pw

    return await hass.async_add_executor_job(_connect)
