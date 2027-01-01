from datetime import timedelta
from unittest.mock import patch

import pytest
from conftest import DIN, make_fake_pw
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pypowerwall.const import (
    CONF_AUTHPATH,
    CONF_CONN_TYPE,
    CONF_GW_PWD,
    CONF_RSA_KEY_PATH,
    CONN_TYPE_CLOUD,
    CONN_TYPE_TEDAPI,
    CONN_TYPE_TEDAPI_V1R,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_CLOUD,
    DOMAIN,
    SITE_INFO_INTERVAL,
)

CONNECT_TARGET = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"
ENTRY_DATA = {CONF_CONN_TYPE: CONN_TYPE_TEDAPI, "host": "192.168.91.1", CONF_GW_PWD: "secret"}


def _entity_state(hass: HomeAssistant, platform: str, unique_id: str):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{DIN}_{unique_id}")
    assert entity_id is not None, f"no {platform} entity registered for unique_id {unique_id}"
    return hass.states.get(entity_id)


async def test_setup_creates_entities_and_unload_removes_them(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DIN,
        data=ENTRY_DATA,
    )
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    battery = _entity_state(hass, "sensor", "battery_level")
    assert float(battery.state) == 42.0

    grid_power = _entity_state(hass, "sensor", "grid_power")
    assert float(grid_power.state) == 100.0

    # conftest's default battery_power is -50.0 (charging), so import > 0, export == 0.
    battery_import_power = _entity_state(hass, "sensor", "battery_import_power")
    assert float(battery_import_power.state) == 50.0

    battery_export_power = _entity_state(hass, "sensor", "battery_export_power")
    assert float(battery_export_power.state) == 0.0

    battery_energy_imported = _entity_state(hass, "sensor", "battery_energy_imported")
    assert float(battery_energy_imported.state) == 5.0
    assert battery_energy_imported.attributes["state_class"] == "total_increasing"
    assert battery_energy_imported.attributes["device_class"] == "energy"

    battery_energy_exported = _entity_state(hass, "sensor", "battery_energy_exported")
    assert float(battery_energy_exported.state) == 3.0

    for key, kwh in (
        ("grid_energy_imported", 2.0),
        ("grid_energy_exported", 1.0),
        ("solar_energy_exported", 4.0),
        ("home_energy_imported", 6.0),
    ):
        counter = _entity_state(hass, "sensor", key)
        assert float(counter.state) == kwh
        assert counter.attributes["state_class"] == "total_increasing"
        assert counter.attributes["device_class"] == "energy"

    grid_connected = _entity_state(hass, "binary_sensor", "grid_connected")
    assert grid_connected.state == "on"

    temp = _entity_state(hass, "sensor", "temp_TETHC--1")
    assert float(temp.state) == 25.0

    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, DIN), entry.entry_id)
    assert device is not None
    assert device.serial_number == DIN

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_v1r_string_sensors_discovery_updates_and_recovery(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DIN,
        data={
            **ENTRY_DATA,
            CONF_CONN_TYPE: CONN_TYPE_TEDAPI_V1R,
            CONF_RSA_KEY_PATH: "/config/pypowerwall.pem",
        },
    )
    entry.add_to_hass(hass)
    pw = make_fake_pw()
    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)

    def string_entries():
        return {
            item.unique_id: item.entity_id
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
            if item.unique_id.startswith(f"{DIN}_string_")
        }

    assert string_entries() == {}
    primary = {
        f"{prefix}_{letter}": value
        for letter in "ABCDEF"
        for prefix, value in (
            ("PVAC_PVMeasuredPower", 1200),
            ("PVAC_PVCurrent", 3.0),
            ("PVAC_PVMeasuredVoltage", 400.0),
        )
    }
    pw.vitals.return_value = {"PVAC--primary": primary}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert len(string_entries()) == 18
    for letter in "ABCDEF":
        for metric, value, unit in (
            ("power", 1200, "W"),
            ("current", 3, "A"),
            ("voltage", 400, "V"),
        ):
            state = _entity_state(hass, "sensor", f"string_PVAC--primary_{letter}_{metric}")
            assert float(state.state) == value
            assert state.attributes["device_class"] == metric
            assert state.attributes["unit_of_measurement"] == unit
            assert state.attributes["state_class"] == "measurement"

    original_entities = string_entries()
    primary["PVAC_PVMeasuredPower_A"] = 0
    primary["PVAC_PVCurrent_A"] = None
    del primary["PVAC_PVMeasuredVoltage_A"]
    pw.vitals.return_value = {
        "PVAC--secondary": {"PVAC_PVMeasuredPower_A": 600},
        "PVAC--primary": primary,
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert len(string_entries()) == 19
    assert original_entities.items() <= string_entries().items()
    assert _entity_state(hass, "sensor", "string_PVAC--primary_A_power").state == "0"
    for metric in ("current", "voltage"):
        assert (
            _entity_state(hass, "sensor", f"string_PVAC--primary_A_{metric}").state == "unavailable"
        )
    assert _entity_state(hass, "sensor", "string_PVAC--secondary_A_power").state == "600"

    pw.vitals.return_value = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _entity_state(hass, "sensor", "string_PVAC--primary_A_power").state == "unavailable"

    pw.vitals.return_value = {"PVAC--primary": primary}
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _entity_state(hass, "sensor", "string_PVAC--primary_A_power").state == "0"
    assert len(string_entries()) == 19
    assert original_entities.items() <= string_entries().items()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_uptime_sensor_is_numeric_seconds(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    # pypowerwall's uptime() returns a Go-style duration string ("62h48m24.07s").
    # Exposing it as text made the logbook record a new entry on every poll, so
    # it is parsed to seconds and declared with a unit (units keep a sensor out
    # of the logbook).
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw(uptime="62h48m24.076725628s")):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    uptime = _entity_state(hass, "sensor", "uptime")
    assert uptime.state == "226104"
    assert uptime.attributes["unit_of_measurement"] == "s"
    assert "non-numeric value" not in caplog.text


async def test_grid_down_marks_binary_sensor_off(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DIN,
        data=ENTRY_DATA,
    )
    entry.add_to_hass(hass)

    pw = make_fake_pw()
    pw.grid_status.return_value = "DOWN"

    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    grid_connected = _entity_state(hass, "binary_sensor", "grid_connected")
    assert grid_connected.state == "off"


async def test_zero_lifetime_counter_reads_unknown_not_reset(hass: HomeAssistant) -> None:
    # One poll with the battery counters at 0 between two real readings: Home Assistant
    # would take N -> 0 -> N as a meter reset and count the whole lifetime again.
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    pw = make_fake_pw()
    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    def battery_meter(imported_wh, exported_wh):
        return lambda verbose=False: (
            {"instant_power": -50.0, "energy_imported": imported_wh, "energy_exported": exported_wh}
            if verbose
            else -50.0
        )

    async def counter_states():
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        return tuple(
            _entity_state(hass, "sensor", key).state
            for key in ("battery_energy_imported", "battery_energy_exported")
        )

    pw.battery.side_effect = battery_meter(0, 0)
    assert await counter_states() == (STATE_UNKNOWN, STATE_UNKNOWN)
    assert float(_entity_state(hass, "sensor", "battery_power").state) == -50.0

    pw.battery.side_effect = battery_meter(5000.0, 3000.0)
    assert await counter_states() == ("5.0", "3.0")


async def test_setup_fails_when_not_connected(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DIN,
        data=ENTRY_DATA,
    )
    entry.add_to_hass(hass)

    pw = make_fake_pw()
    pw.is_connected.return_value = False

    with patch(CONNECT_TARGET, return_value=pw):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_lan_entry_defaults_to_fast_scan_interval(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)


async def test_v1r_entry_defaults_to_fast_scan_interval(hass: HomeAssistant) -> None:
    """v1r has the grid controls Cloud/FleetAPI have, but polls the LAN gateway."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DIN,
        data={**ENTRY_DATA, CONF_CONN_TYPE: CONN_TYPE_TEDAPI_V1R, CONF_RSA_KEY_PATH: "/key.pem"},
    )
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)


async def test_cloud_entry_defaults_to_slow_scan_interval(hass: HomeAssistant) -> None:
    cloud_din = "CLOUD00-00-E--TG000000000000"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=cloud_din,
        data={CONF_CONN_TYPE: CONN_TYPE_CLOUD, CONF_AUTHPATH: "/config/pypowerwall"},
    )
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw(din=cloud_din)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL_CLOUD)


async def test_cloud_entry_explicit_scan_interval_overrides_cloud_default(
    hass: HomeAssistant,
) -> None:
    cloud_din = "CLOUD01-00-E--TG000000000001"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=cloud_din,
        data={CONF_CONN_TYPE: CONN_TYPE_CLOUD, CONF_AUTHPATH: "/config/pypowerwall"},
        options={"scan_interval": 20},
    )
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw(din=cloud_din)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.update_interval == timedelta(seconds=20)


@pytest.mark.parametrize(
    ("key", "alert"),
    [
        ("battery_calibration", "BatteryCalibration"),
        ("battery_calibration", "CalibrationRequested"),
        ("battery_fault", "BatteryFault"),
        ("grid_manually_disconnected", "ScheduledIslandContactorOpen"),
        ("self_consumption_reserve_limit", "SelfConsumptionReservedLimit"),
        ("solar_charge_only_limited", "SolarChargeOnlyLimited"),
        ("backfeed_limited", "BackfeedLimited"),
        ("site_min_power_limited", "SiteMinPowerLimited"),
    ],
)
async def test_alert_binary_sensors_are_disabled_by_default(
    hass: HomeAssistant, key: str, alert: str
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw(alerts=[alert])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_{key}")
    assert entity_id is not None
    assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id) is None


async def test_available_power_sensors_appear_once_reported(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)
    pw = make_fake_pw()
    pw.vitals.return_value = {"TEPOD--1707000-00-A--TG1": {"POD_nom_energy_remaining": 6000}}
    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    keys = ("battery_available_charge_power", "battery_available_discharge_power")
    for key in keys:
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_{key}") is None

    pw.vitals.return_value = {
        "TEPOD--1092170-03-E--TG1": {
            "POD_available_charge_power": 7000,
            "POD_available_dischg_power": 7000,
        },
        "TEPOD--1092170-03-E--TG2": {
            "POD_available_charge_power": 0,
            "POD_available_dischg_power": 8570,
        },
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    charge = _entity_state(hass, "sensor", "battery_available_charge_power")
    discharge = _entity_state(hass, "sensor", "battery_available_discharge_power")
    assert float(charge.state) == 7000
    assert float(discharge.state) == 15570
    for state in (charge, discharge):
        assert state.attributes["device_class"] == "power"
        assert state.attributes["unit_of_measurement"] == "W"
        assert state.attributes["state_class"] == "measurement"

    pw.vitals.return_value = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    for key in keys:
        assert _entity_state(hass, "sensor", key).state == STATE_UNKNOWN


async def test_site_info_sensors(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    for key in ("site_import_limit", "site_export_limit"):
        state = _entity_state(hass, "sensor", key)
        assert state.state == STATE_UNKNOWN
        assert state.attributes["unit_of_measurement"] == "kW"
        assert state.attributes["device_class"] == "power"
    power = _entity_state(hass, "sensor", "nominal_system_power")
    assert float(power.state) == 11.5
    assert power.attributes["unit_of_measurement"] == "kW"

    registry = er.async_get(hass)
    for key in ("site_import_limit", "site_export_limit", "nominal_system_power"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_{key}")
        assert registry.async_get(entity_id).entity_category is EntityCategory.DIAGNOSTIC


async def test_no_site_info_sensors_without_site_info(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    with patch(CONNECT_TARGET, return_value=make_fake_pw(site_info=None)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    for key in ("site_import_limit", "site_export_limit", "nominal_system_power"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_{key}") is None


async def test_site_info_is_read_at_most_every_interval(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)
    payload = {"nominal_system_power_kW": 7.0}
    pw = make_fake_pw(site_info=payload)

    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coordinator = entry.runtime_data

    def site_info_reads() -> int:
        return sum(1 for c in pw.poll.call_args_list if c.args[:1] == ("/api/site_info",))

    assert site_info_reads() == 1
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_site_import_limit") is None

    await coordinator.async_refresh()
    assert site_info_reads() == 1

    payload.update({"max_site_meter_power_kW": 6.3, "min_site_meter_power_kW": -1000000000})
    coordinator._site_info_read -= SITE_INFO_INTERVAL
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert site_info_reads() == 2
    assert float(_entity_state(hass, "sensor", "site_import_limit").state) == 6.3
    assert _entity_state(hass, "sensor", "site_export_limit").state == STATE_UNKNOWN

    pw.poll.side_effect = Exception("gateway timeout")
    coordinator._site_info_read -= SITE_INFO_INTERVAL
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert float(_entity_state(hass, "sensor", "site_import_limit").state) == 6.3
    assert float(_entity_state(hass, "sensor", "nominal_system_power").state) == 7.0
