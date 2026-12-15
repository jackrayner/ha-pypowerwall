"""Binary sensor platform for pypowerwall."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import PypowerwallConfigEntry
from .const import CONF_CONN_TYPE, GRID_SETTINGS_READ_ONLY_CONN_TYPES
from .coordinator import PowerwallDataUpdateCoordinator
from .entity import PowerwallEntity


@dataclass(frozen=True, kw_only=True)
class PowerwallAlertBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a binary sensor that is on while any of its named gateway alerts is active."""

    alerts: tuple[str, ...]


# All disabled by default: they only mirror whether an alert is currently reported, and
# some alert meanings are community-sourced (see docs/alerts.md).
ALERT_BINARY_SENSOR_DESCRIPTIONS: tuple[PowerwallAlertBinarySensorDescription, ...] = (
    PowerwallAlertBinarySensorDescription(
        key="battery_calibration",
        translation_key="battery_calibration",
        # CalibrationRequested is what the gateway reported during a calibration in
        # issue #103; BatteryCalibration was seen on another system, so keep both.
        alerts=("BatteryCalibration", "CalibrationRequested"),
    ),
    PowerwallAlertBinarySensorDescription(
        key="battery_fault",
        translation_key="battery_fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        alerts=("BatteryFault",),
    ),
    PowerwallAlertBinarySensorDescription(
        key="grid_manually_disconnected",
        translation_key="grid_manually_disconnected",
        alerts=("ScheduledIslandContactorOpen",),
    ),
    PowerwallAlertBinarySensorDescription(
        key="self_consumption_reserve_limit",
        translation_key="self_consumption_reserve_limit",
        alerts=("SelfConsumptionReservedLimit",),
    ),
    PowerwallAlertBinarySensorDescription(
        key="solar_charge_only_limited",
        translation_key="solar_charge_only_limited",
        alerts=("SolarChargeOnlyLimited",),
    ),
    PowerwallAlertBinarySensorDescription(
        key="backfeed_limited",
        translation_key="backfeed_limited",
        alerts=("BackfeedLimited",),
    ),
    PowerwallAlertBinarySensorDescription(
        key="site_min_power_limited",
        translation_key="site_min_power_limited",
        alerts=("SiteMinPowerLimited",),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PypowerwallConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up pypowerwall binary sensors from a config entry."""
    coordinator = entry.runtime_data
    entities: list[PowerwallEntity] = [
        PowerwallGridConnectedBinarySensor(coordinator),
        *(
            PowerwallAlertBinarySensor(coordinator, description)
            for description in ALERT_BINARY_SENSOR_DESCRIPTIONS
        ),
    ]
    if entry.data[CONF_CONN_TYPE] in GRID_SETTINGS_READ_ONLY_CONN_TYPES:
        entities.append(PowerwallGridChargingBinarySensor(coordinator))
    async_add_entities(entities)


class PowerwallGridConnectedBinarySensor(PowerwallEntity, BinarySensorEntity):
    """Whether the Powerwall gateway is currently connected to the grid."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "grid_connected"

    def __init__(self, coordinator: PowerwallDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._din}_grid_connected"

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.grid_connected


class PowerwallGridChargingBinarySensor(PowerwallEntity, BinarySensorEntity):
    """Read-only grid charging setting, for modes that can read but not write it.

    See GRID_SETTINGS_READ_ONLY_CONN_TYPES; writable modes get switch.py's switch.
    """

    _attr_translation_key = "grid_charging"

    def __init__(self, coordinator: PowerwallDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._din}_grid_charging"

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.grid_charging


class PowerwallAlertBinarySensor(PowerwallEntity, BinarySensorEntity):
    """On while the gateway reports any of the alerts named by the description."""

    entity_description: PowerwallAlertBinarySensorDescription
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: PowerwallDataUpdateCoordinator,
        description: PowerwallAlertBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{self._din}_{description.key}"

    @property
    def is_on(self) -> bool:
        active = self.coordinator.data.alerts
        return any(alert in active for alert in self.entity_description.alerts)
