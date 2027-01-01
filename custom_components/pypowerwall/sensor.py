"""Sensor platform for pypowerwall."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import PypowerwallConfigEntry
from .const import (
    CONF_CONN_TYPE,
    GRID_EXPORT_MODES,
    GRID_SETTINGS_READ_ONLY_CONN_TYPES,
    NETWORK_INTERFACES,
    TARIFF_CONN_TYPES,
)
from .coordinator import FAN_SIGNALS, PowerwallData, PowerwallDataUpdateCoordinator
from .entity import PowerwallEntity


@dataclass(frozen=True, kw_only=True)
class PowerwallSensorDescription(SensorEntityDescription):
    """Describes a pypowerwall sensor backed by a PowerwallData field."""

    value_fn: Callable[[PowerwallData], object]
    attributes_fn: Callable[[PowerwallData], dict[str, object]] | None = None


@dataclass(frozen=True, kw_only=True)
class PowerwallNetworkSensorDescription(PowerwallSensorDescription):
    """Describes a sensor backed by the gateway's network status.

    ``interface`` is the network_status() interface the sensor needs (None for one
    that reads them all); the sensor is only added once the gateway reports it.
    """

    interface: str | None = None


_GO_DURATION = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?$")


def _uptime_seconds(data: PowerwallData) -> int | None:
    """Gateway uptime in whole seconds.

    pypowerwall's uptime() is a Go-style duration string ("62h48m24.07s"), or a
    plain number of seconds on some paths. A numeric value with a unit keeps the
    sensor out of the logbook, which logs every state change of a text sensor
    (and this one changes on every poll).
    """
    raw = data.uptime
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        return int(float(text))
    except ValueError:
        pass
    match = _GO_DURATION.match(text)
    if not text or match is None:
        return None
    hours, minutes, seconds = match.groups()
    return int(int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0))


STRING_SENSOR_DESCRIPTIONS = (
    SensorEntityDescription(
        key="power",
        translation_key="string_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="current",
        translation_key="string_current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="voltage",
        translation_key="string_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
)


def _battery_import_power(data: PowerwallData) -> float | None:
    """Power flowing into the battery (charging) as a positive value, else 0."""
    if data.battery_power is None:
        return None
    return max(-data.battery_power, 0)


def _battery_export_power(data: PowerwallData) -> float | None:
    """Power flowing out of the battery (discharging) as a positive value, else 0."""
    if data.battery_power is None:
        return None
    return max(data.battery_power, 0)


def _grid_import_power(data: PowerwallData) -> float | None:
    """Power drawn from the grid as a positive value, else 0.

    Opposite polarity from battery: pypowerwall's own /api/meters/aggregates
    glossary defines the site meter's energy_imported as "kWh pulled from
    grid" and energy_exported as "kWh pushed to grid" (README.md's Example API
    Calls section, further down from the sample payload). In that same sample
    payload, site.instant_power is -23 while the battery (instant_power=1200,
    positive per _battery_export_power's convention) is discharging and, with
    solar's 10W added in, comfortably covers load's 1182.5W with a small
    surplus -- i.e. the home is a net exporter at that instant. So negative
    site/grid instant_power means exporting to the grid, positive means
    importing from it: the reverse of battery_power's charge/discharge sign.
    Don't copy battery's polarity here.
    """
    if data.grid_power is None:
        return None
    return max(data.grid_power, 0)


def _grid_export_power(data: PowerwallData) -> float | None:
    """Power pushed to the grid as a positive value, else 0. See _grid_import_power."""
    if data.grid_power is None:
        return None
    return max(-data.grid_power, 0)


def _active_network(data: PowerwallData) -> str | None:
    """The interface carrying the gateway's default route (wifi, eth or gsm)."""
    for name, interface in (data.network or {}).items():
        if interface.get("active_route"):
            return name
    return None


def _signal_strength(data: PowerwallData, name: str) -> int | None:
    """Signal strength (%) of one interface, None while it is missing or disabled."""
    interface = (data.network or {}).get(name)
    if not interface or not interface.get("enabled"):
        return None
    return interface.get("signal_strength_percent")


def _trapezoidal_energy_delta_kwh(power1: float, power2: float, elapsed_seconds: float) -> float:
    """Trapezoidal-rule energy (kWh) delta between two power (W) samples.

    Averages the two power readings and multiplies by elapsed time, i.e. the
    area of the trapezoid between them -- a closer approximation of the true
    integral than assuming power was constant at either endpoint for the
    whole interval. W * h / 1000 = kWh.
    """
    avg_power_w = (power1 + power2) / 2
    elapsed_hours = elapsed_seconds / 3600
    return avg_power_w * elapsed_hours / 1000


SENSOR_DESCRIPTIONS: tuple[PowerwallSensorDescription, ...] = (
    PowerwallSensorDescription(
        key="battery_level",
        translation_key="battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.battery_level,
    ),
    PowerwallSensorDescription(
        key="battery_level_app",
        translation_key="battery_level_app",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.battery_level_app,
    ),
    PowerwallSensorDescription(
        key="backup_time_remaining",
        translation_key="backup_time_remaining",
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.backup_time_remaining,
    ),
    PowerwallSensorDescription(
        key="grid_power",
        translation_key="grid_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.grid_power,
    ),
    PowerwallSensorDescription(
        key="grid_import_power",
        translation_key="grid_import_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_grid_import_power,
    ),
    PowerwallSensorDescription(
        key="grid_export_power",
        translation_key="grid_export_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_grid_export_power,
    ),
    PowerwallSensorDescription(
        key="solar_power",
        translation_key="solar_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.solar_power,
    ),
    PowerwallSensorDescription(
        key="battery_power",
        translation_key="battery_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.battery_power,
    ),
    PowerwallSensorDescription(
        key="battery_import_power",
        translation_key="battery_import_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_import_power,
    ),
    PowerwallSensorDescription(
        key="battery_export_power",
        translation_key="battery_export_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_export_power,
    ),
    PowerwallSensorDescription(
        key="battery_energy_imported",
        translation_key="battery_energy_imported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.battery_energy_imported,
    ),
    PowerwallSensorDescription(
        key="battery_energy_exported",
        translation_key="battery_energy_exported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.battery_energy_exported,
    ),
    PowerwallSensorDescription(
        key="grid_energy_imported",
        translation_key="grid_energy_imported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.grid_energy_imported,
    ),
    PowerwallSensorDescription(
        key="grid_energy_exported",
        translation_key="grid_energy_exported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.grid_energy_exported,
    ),
    PowerwallSensorDescription(
        key="solar_energy_exported",
        translation_key="solar_energy_exported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.solar_energy_exported,
    ),
    PowerwallSensorDescription(
        key="home_energy_imported",
        translation_key="home_energy_imported",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.home_energy_imported,
    ),
    PowerwallSensorDescription(
        key="home_power",
        translation_key="home_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.home_power,
    ),
    PowerwallSensorDescription(
        key="grid_status",
        translation_key="grid_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.grid_status,
    ),
    PowerwallSensorDescription(
        key="alert_count",
        translation_key="alert_count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: len(data.alerts),
        attributes_fn=lambda data: {"alerts": data.alerts},
    ),
    PowerwallSensorDescription(
        key="firmware_version",
        translation_key="firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.version,
    ),
    PowerwallSensorDescription(
        key="uptime",
        translation_key="uptime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_uptime_seconds,
    ),
)

# Client-side Riemann-sum (trapezoidal) energy estimates, one per power source_fn
# above -- see PowerwallEnergyIntegrationSensor for why these ship disabled by
# default. (key, translation_key, source_fn) rather than a dataclass since the
# sensor class needs the raw source_fn as a constructor arg, not something read
# off a shared PowerwallSensorDescription-style entity_description.
ENERGY_INTEGRATION_SENSORS: tuple[tuple[str, str, Callable[[PowerwallData], float | None]], ...] = (
    ("battery_import_energy", "battery_import_energy", _battery_import_power),
    ("battery_export_energy", "battery_export_energy", _battery_export_power),
    ("grid_import_energy", "grid_import_energy", _grid_import_power),
    ("grid_export_energy", "grid_export_energy", _grid_export_power),
    ("home_energy", "home_energy", lambda data: data.home_power),
)


# Added once a poll reports a value: only Powerwall 2 over TEDAPI does today, so
# other systems don't get a sensor stuck at unknown.
AVAILABLE_POWER_SENSOR_DESCRIPTIONS: tuple[PowerwallSensorDescription, ...] = tuple(
    PowerwallSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data, key=key: getattr(data, key),
    )
    for key in ("battery_available_charge_power", "battery_available_discharge_power")
)


TARIFF_SENSOR_DESCRIPTIONS: tuple[PowerwallSensorDescription, ...] = tuple(
    PowerwallSensorDescription(
        key=key,
        translation_key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data, key=key: getattr(data, key),
    )
    for key in ("tariff_name", "tariff_utility", "tariff_code", "tariff_currency")
)

# Read-only grid export setting, for modes that can read but not write it (see
# GRID_SETTINGS_READ_ONLY_CONN_TYPES); writable modes get select.py's select.
GRID_EXPORT_SENSOR_DESCRIPTION = PowerwallSensorDescription(
    key="grid_export",
    translation_key="grid_export",
    device_class=SensorDeviceClass.ENUM,
    options=GRID_EXPORT_MODES,
    value_fn=lambda data: data.grid_export,
)


# From network_status() (TEDAPI, hybrid and v1r modes). No Ethernet signal sensor:
# the gateway reports 0 % for a wired link.
NETWORK_SENSOR_DESCRIPTIONS: tuple[PowerwallNetworkSensorDescription, ...] = (
    PowerwallNetworkSensorDescription(
        key="active_network",
        translation_key="active_network",
        device_class=SensorDeviceClass.ENUM,
        options=list(NETWORK_INTERFACES),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_active_network,
    ),
    PowerwallNetworkSensorDescription(
        key="wifi_signal_strength",
        translation_key="wifi_signal_strength",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        interface="wifi",
        value_fn=lambda data: _signal_strength(data, "wifi"),
    ),
    PowerwallNetworkSensorDescription(
        key="cellular_signal_strength",
        translation_key="cellular_signal_strength",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        interface="gsm",
        value_fn=lambda data: _signal_strength(data, "gsm"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PypowerwallConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up pypowerwall sensors from a config entry."""
    coordinator = entry.runtime_data

    async_add_entities(
        PowerwallSensor(coordinator, description) for description in SENSOR_DESCRIPTIONS
    )

    if entry.data[CONF_CONN_TYPE] in GRID_SETTINGS_READ_ONLY_CONN_TYPES:
        async_add_entities([PowerwallSensor(coordinator, GRID_EXPORT_SENSOR_DESCRIPTION)])

    if entry.data[CONF_CONN_TYPE] in TARIFF_CONN_TYPES:
        async_add_entities(
            PowerwallSensor(coordinator, description) for description in TARIFF_SENSOR_DESCRIPTIONS
        )

    async_add_entities(
        PowerwallEnergyIntegrationSensor(coordinator, source_fn, key, translation_key)
        for key, translation_key, source_fn in ENERGY_INTEGRATION_SENSORS
    )

    added_available_power: set[str] = set()

    @callback
    def _add_available_power_sensors() -> None:
        new = [
            description
            for description in AVAILABLE_POWER_SENSOR_DESCRIPTIONS
            if description.key not in added_available_power
            and description.value_fn(coordinator.data) is not None
        ]
        if not new:
            return
        added_available_power.update(description.key for description in new)
        async_add_entities(PowerwallSensor(coordinator, description) for description in new)

    _add_available_power_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_available_power_sensors))

    known_temp_devices: set[str] = set()

    @callback
    def _add_new_temp_sensors() -> None:
        new_devices = set(coordinator.data.temps) - known_temp_devices
        if not new_devices:
            return
        known_temp_devices.update(new_devices)
        async_add_entities(PowerwallTempSensor(coordinator, device) for device in new_devices)

    _add_new_temp_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_temp_sensors))

    known_fan_sensors: set[tuple[str, str]] = set()

    @callback
    def _add_new_fan_sensors() -> None:
        new_fans = {
            (device, signal)
            for device, signals in coordinator.data.fans.items()
            for signal in signals
        } - known_fan_sensors
        if not new_fans:
            return
        known_fan_sensors.update(new_fans)
        async_add_entities(
            PowerwallFanSensor(coordinator, device, signal) for device, signal in new_fans
        )

    _add_new_fan_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_fan_sensors))

    known_string_sensors: set[tuple[str, str, str]] = set()

    @callback
    def _add_new_string_sensors() -> None:
        new_sensors = []
        for device, strings in coordinator.data.strings.items():
            for string, readings in strings.items():
                for description in STRING_SENSOR_DESCRIPTIONS:
                    key = (device, string, description.key)
                    if description.key not in readings or key in known_string_sensors:
                        continue
                    known_string_sensors.add(key)
                    new_sensors.append(
                        PowerwallStringSensor(coordinator, device, string, description)
                    )
        if new_sensors:
            async_add_entities(new_sensors)

    _add_new_string_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_string_sensors))

    known_network_sensors: set[str] = set()

    @callback
    def _add_new_network_sensors() -> None:
        # Added once the gateway has answered, so modes and gateways without
        # network_status() don't get permanently unavailable entities.
        network = coordinator.data.network
        if network is None:
            return
        new = [
            description
            for description in NETWORK_SENSOR_DESCRIPTIONS
            if description.key not in known_network_sensors
            and (description.interface is None or description.interface in network)
        ]
        if not new:
            return
        known_network_sensors.update(description.key for description in new)
        async_add_entities(PowerwallNetworkSensor(coordinator, description) for description in new)

    _add_new_network_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_network_sensors))


class PowerwallSensor(PowerwallEntity, SensorEntity):
    """A pypowerwall sensor driven by a PowerwallSensorDescription."""

    entity_description: PowerwallSensorDescription

    def __init__(
        self, coordinator: PowerwallDataUpdateCoordinator, description: PowerwallSensorDescription
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{self._din}_{description.key}"

    @property
    def native_value(self):
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self):
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.coordinator.data)


class PowerwallNetworkSensor(PowerwallSensor):
    """A sensor from the gateway's network status, unavailable while it is unknown."""

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.network is not None


class PowerwallTempSensor(PowerwallEntity, SensorEntity):
    """A temperature sensor for a single Powerwall battery device."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PowerwallDataUpdateCoordinator, device: str) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{self._din}_temp_{device}"
        self._attr_translation_key = "battery_temp"
        self._attr_translation_placeholders = {"device": device}

    @property
    def native_value(self):
        return self.coordinator.data.temps.get(self._device)

    @property
    def available(self) -> bool:
        return super().available and self._device in self.coordinator.data.temps


class PowerwallFanSensor(PowerwallEntity, SensorEntity):
    """A fan speed (RPM) or drive duty cycle (%) sensor for one Powerwall 3 inverter fan."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: PowerwallDataUpdateCoordinator, device: str, signal: str
    ) -> None:
        super().__init__(coordinator)
        if signal not in FAN_SIGNALS:
            raise ValueError(f"Unknown fan signal: {signal}")
        kind, fan = signal.removeprefix("PCH_Fan").split("_")
        self._device = device
        self._signal = signal
        self._attr_unique_id = f"{self._din}_{signal}_{device}"
        self._attr_translation_key = "fan_speed" if kind == "Speed" else "fan_duty"
        self._attr_translation_placeholders = {"device": device, "fan": fan}
        self._attr_native_unit_of_measurement = (
            REVOLUTIONS_PER_MINUTE if kind == "Speed" else PERCENTAGE
        )

    @property
    def native_value(self):
        return self.coordinator.data.fans.get(self._device, {}).get(self._signal)

    @property
    def available(self) -> bool:
        return super().available and self._device in self.coordinator.data.fans


class PowerwallStringSensor(PowerwallEntity, SensorEntity):
    """A solar string measurement identified by inverter DIN and string letter."""

    def __init__(
        self,
        coordinator: PowerwallDataUpdateCoordinator,
        device: str,
        string: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._device = device
        self._string = string
        self._attr_unique_id = f"{self._din}_string_{device}_{string}_{description.key}"
        self._attr_translation_placeholders = {"device": device, "string": string}

    @property
    def native_value(self) -> float | None:
        return (
            self.coordinator.data.strings.get(self._device, {})
            .get(self._string, {})
            .get(self.entity_description.key)
        )

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


class PowerwallEnergyIntegrationSensor(PowerwallEntity, RestoreEntity, SensorEntity):
    """Client-side Riemann-sum (trapezoidal) energy estimate for a power source_fn.

    Unlike every other sensor in this platform, this one is stateful: it keeps a
    running total plus the last (power, timestamp) sample so it can integrate
    the trapezoid between consecutive coordinator updates, and it must survive
    Home Assistant restarts without resetting to zero since it's an accumulator
    -- hence RestoreEntity, restoring the running total from the last known
    state in async_added_to_hass rather than the usual pure coordinator-data
    read every other sensor here uses.

    This exists as a fallback for battery_energy_imported/_exported (and a
    same-idea addition for grid/home), which read the gateway's own lifetime
    meter counters and are more accurate -- but on some hardware those fields
    don't populate reliably. A client-side power integration is a strictly
    worse approximation (missed samples between polls, no sub-interval
    resolution) than the real meter, so this ships opt-in only:
    _attr_entity_registry_enabled_default = False on every instance. Don't
    flip that default without discussion -- it's the deliberate point of this
    class.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: PowerwallDataUpdateCoordinator,
        source_fn: Callable[[PowerwallData], float | None],
        key: str,
        translation_key: str,
    ) -> None:
        super().__init__(coordinator)
        self._source_fn = source_fn
        self._attr_unique_id = f"{self._din}_{key}"
        self._attr_translation_key = translation_key
        self._total_kwh = 0.0
        self._last_power: float | None = None
        self._last_updated: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in ("unknown", "unavailable"):
            try:
                self._total_kwh = float(last_state.state)
            except ValueError:
                self._total_kwh = 0.0

    @callback
    def _handle_coordinator_update(self) -> None:
        current_power = self._source_fn(self.coordinator.data)
        now = dt_util.utcnow()
        if self._last_power is not None and current_power is not None:
            elapsed_seconds = (now - self._last_updated).total_seconds()
            self._total_kwh += _trapezoidal_energy_delta_kwh(
                self._last_power, current_power, elapsed_seconds
            )
        if current_power is not None:
            self._last_power = current_power
            self._last_updated = now
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float:
        return round(self._total_kwh, 3)
