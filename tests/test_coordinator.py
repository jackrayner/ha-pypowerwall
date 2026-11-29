import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pypowerwall.const import (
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
    NETWORK_STATUS_INTERVAL,
    NETWORK_STATUS_MAX_MISSES,
    POWERWALL_REQUEST_TIMEOUT,
)
from custom_components.pypowerwall.coordinator import (
    PowerwallData,
    PowerwallDataUpdateCoordinator,
    _extract_network,
    _fetch_data,
    _hold_counter_jitter,
    _sum_pod_power,
    async_connect_powerwall,
    build_powerwall_kwargs,
)


def _make_pw(**overrides):
    pw = MagicMock()
    pw.site_name.return_value = overrides.get("site_name", "Test Site")
    pw.version.return_value = overrides.get("version", "23.44.0")
    pw.din.return_value = overrides.get("din", "1232100-00-E--TG123456789ABC")
    pw.uptime.return_value = overrides.get("uptime", "1 day, 2:03:04")
    pw.grid_status.return_value = overrides.get("grid_status", "UP")
    pw.level.side_effect = lambda scale=False: 60.0 if scale else 55.4
    pw.get_reserve.return_value = overrides.get("battery_reserve", 20.0)
    pw.get_mode.return_value = overrides.get("battery_mode", "self_consumption")
    pw.get_time_remaining.return_value = overrides.get("backup_time_remaining", 12.345)
    grid_power = overrides.get("grid_power", 123.456)
    grid_meter = {
        "instant_power": grid_power,
        "energy_imported": overrides.get("grid_energy_imported_wh", 2000.0),
        "energy_exported": overrides.get("grid_energy_exported_wh", 1000.0),
    }
    pw.grid.side_effect = lambda verbose=False, m=grid_meter: m if verbose else m["instant_power"]
    solar_power = overrides.get("solar_power", 2345.6)
    solar_meter = {
        "instant_power": solar_power,
        "energy_imported": overrides.get("solar_energy_imported_wh", 0),
        "energy_exported": overrides.get("solar_energy_exported_wh", 4000.0),
    }
    pw.solar.side_effect = lambda verbose=False, m=solar_meter: m if verbose else m["instant_power"]
    battery_power = overrides.get("battery_power", -500.0)
    battery_energy_imported_wh = overrides.get("battery_energy_imported_wh", 5000.0)
    battery_energy_exported_wh = overrides.get("battery_energy_exported_wh", 3000.0)
    pw.battery.side_effect = lambda verbose=False: (
        {
            "instant_power": battery_power,
            "energy_imported": battery_energy_imported_wh,
            "energy_exported": battery_energy_exported_wh,
        }
        if verbose
        else battery_power
    )
    home_power = overrides.get("home_power", 1968.0)
    home_meter = {
        "instant_power": home_power,
        "energy_imported": overrides.get("home_energy_imported_wh", 6000.0),
        "energy_exported": overrides.get("home_energy_exported_wh", 0),
    }
    pw.home.side_effect = lambda verbose=False, m=home_meter: m if verbose else m["instant_power"]
    pw.temps.return_value = overrides.get("temps", {"TETHC--abc123": 24.5})
    pw.vitals.return_value = overrides.get("vitals")
    pw.alerts.return_value = overrides.get("alerts", ["SystemConnectedToGrid"])
    return pw


class TestFetchData:
    def test_string_readings_share_vitals_poll_with_fans(self):
        pw = _make_pw(
            vitals={
                "PVAC--primary": {
                    "PVAC_PVMeasuredPower_A": 1200.5,
                    "PVAC_PVCurrent_A": 3.25,
                    "PVAC_PVMeasuredVoltage_A": 369.38,
                    "PVAC_PVMeasuredPower_F": 0,
                    "PVAC_PVCurrent_F": None,
                    "PVAC_PvState_A": "Pv_Active",
                    "PVAC_Pout": 5000,
                },
                "PVAC--secondary": {"PVAC_PVMeasuredPower_A": 700},
                "TEPINV--primary": {"PCH_FanSpeed_A": 1200},
                "PVAC--missing": None,
                "PVAC--empty": {},
            }
        )
        data = _fetch_data(pw, CONN_TYPE_TEDAPI_V1R)
        assert data.strings == {
            "PVAC--primary": {
                "A": {"power": 1200.5, "current": 3.25, "voltage": 369.38},
                "F": {"power": 0, "current": None},
            },
            "PVAC--secondary": {"A": {"power": 700}},
        }
        assert data.fans["TEPINV--primary"]["PCH_FanSpeed_A"] == 1200
        pw.vitals.assert_called_once_with()

    @pytest.mark.parametrize("vitals", [None, {}, {"TEPOD--battery": {"HVP_PackTempMax": 25}}])
    def test_no_string_data(self, vitals):
        assert _fetch_data(_make_pw(vitals=vitals)).strings == {}

    def test_maps_all_fields(self):
        pw = _make_pw()
        data = _fetch_data(pw)

        assert isinstance(data, PowerwallData)
        assert data.site_name == "Test Site"
        assert data.din == "1232100-00-E--TG123456789ABC"
        assert data.grid_status == "UP"
        assert data.grid_connected is True
        assert data.battery_level == 55.4
        assert data.battery_level_app == 60.0
        assert data.battery_reserve == 20.0
        assert data.battery_mode == "self_consumption"
        assert data.backup_time_remaining == 12.3
        assert data.grid_power == 123
        assert data.solar_power == 2346
        assert data.battery_power == -500
        assert data.battery_energy_imported == 5.0
        assert data.battery_energy_exported == 3.0
        assert data.grid_energy_imported == 2.0
        assert data.grid_energy_exported == 1.0
        assert data.solar_energy_exported == 4.0
        assert data.home_energy_imported == 6.0
        assert data.home_power == 1968
        assert data.temps == {"TETHC--abc123": 24.5}
        assert data.alerts == ["SystemConnectedToGrid"]

    def test_grid_down_is_not_connected(self):
        data = _fetch_data(_make_pw(grid_status="DOWN"))
        assert data.grid_connected is False

    def test_grid_syncing_is_not_connected(self):
        data = _fetch_data(_make_pw(grid_status="SYNCING"))
        assert data.grid_connected is False

    def test_grid_status_none_leaves_connected_none(self):
        data = _fetch_data(_make_pw(grid_status=None))
        assert data.grid_connected is None
        assert data.grid_status is None

    def test_missing_optional_values_stay_none(self):
        pw = _make_pw()
        pw.get_reserve.return_value = None
        pw.get_time_remaining.return_value = None
        data = _fetch_data(pw)
        assert data.battery_reserve is None
        assert data.backup_time_remaining is None

    def test_site_solar_load_meters_missing_leave_power_and_energy_none(self):
        pw = _make_pw()
        for meter in (pw.grid, pw.solar, pw.home):
            meter.side_effect = lambda verbose=False: None
        data = _fetch_data(pw)
        assert data.grid_power is None
        assert data.solar_power is None
        assert data.home_power is None
        assert data.grid_energy_imported is None
        assert data.grid_energy_exported is None
        assert data.solar_energy_exported is None
        assert data.home_energy_imported is None

    def test_alerts_sorted(self):
        data = _fetch_data(_make_pw(alerts=["Zeta", "Alpha"]))
        assert data.alerts == ["Alpha", "Zeta"]

    def test_battery_meter_missing_leaves_power_and_energy_none(self):
        pw = _make_pw()
        pw.battery.side_effect = lambda verbose=False: None
        data = _fetch_data(pw)
        assert data.battery_power is None
        assert data.battery_energy_imported is None
        assert data.battery_energy_exported is None

    def test_zero_lifetime_counter_becomes_none(self):
        data = _fetch_data(_make_pw(battery_energy_imported_wh=0))
        assert data.battery_power == -500
        assert data.battery_energy_imported is None
        assert data.battery_energy_exported == 3.0

    def test_missing_lifetime_counters_become_none(self):
        pw = _make_pw()
        pw.battery.side_effect = lambda verbose=False: (
            {"instant_power": -500.0} if verbose else -500.0
        )
        data = _fetch_data(pw)
        assert data.battery_power == -500
        assert data.battery_energy_imported is None
        assert data.battery_energy_exported is None

    def test_small_lifetime_counter_still_reported(self):
        data = _fetch_data(_make_pw(battery_energy_imported_wh=1.0))
        assert data.battery_energy_imported == 0.001

    def test_missing_temps_and_alerts_default_empty(self):
        pw = _make_pw()
        pw.temps.return_value = None
        pw.alerts.return_value = None
        data = _fetch_data(pw)
        assert data.temps == {}
        assert data.alerts == []

    def test_grid_charging_and_export_not_polled_without_conn_type(self):
        pw = _make_pw()
        data = _fetch_data(pw)
        assert data.grid_charging is None
        assert data.grid_export is None
        pw.get_grid_charging.assert_not_called()
        pw.get_grid_export.assert_not_called()

    @pytest.mark.parametrize("conn_type", [CONN_TYPE_LOCAL, CONN_TYPE_HYBRID])
    def test_grid_charging_and_export_not_polled_for_local_or_hybrid(self, conn_type):
        pw = _make_pw()
        data = _fetch_data(pw, conn_type)
        assert data.grid_charging is None
        assert data.grid_export is None
        pw.get_grid_charging.assert_not_called()
        pw.get_grid_export.assert_not_called()

    def test_grid_charging_and_export_polled_for_tedapi(self):
        pw = _make_pw()
        pw.get_grid_charging.return_value = False
        pw.get_grid_export.return_value = "never"
        data = _fetch_data(pw, CONN_TYPE_TEDAPI)
        assert data.grid_charging is False
        assert data.grid_export == "never"

    def test_grid_charging_and_export_polled_for_cloud(self):
        pw = _make_pw()
        pw.get_grid_charging.return_value = True
        pw.get_grid_export.return_value = "pv_only"
        data = _fetch_data(pw, CONN_TYPE_CLOUD)
        assert data.grid_charging is True
        assert data.grid_export == "pv_only"

    def test_grid_charging_and_export_polled_for_fleetapi(self):
        pw = _make_pw()
        pw.get_grid_charging.return_value = False
        pw.get_grid_export.return_value = "never"
        data = _fetch_data(pw, CONN_TYPE_FLEETAPI)
        assert data.grid_charging is False
        assert data.grid_export == "never"

    def test_grid_charging_and_export_polled_for_v1r(self):
        pw = _make_pw()
        pw.get_grid_charging.return_value = False
        pw.get_grid_export.return_value = "pv_only"
        data = _fetch_data(pw, CONN_TYPE_TEDAPI_V1R)
        assert data.grid_charging is False
        assert data.grid_export == "pv_only"


class TestTariff:
    TARIFF = {
        "code": "SCE-TOU-PRIME",
        "name": "Time of Use Prime",
        "utility": "SCE",
        "currency": "USD",
    }

    def test_polled_for_cloud_and_fleetapi(self):
        for conn_type in (CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI):
            pw = _make_pw()
            pw.get_tariff.return_value = self.TARIFF
            data = _fetch_data(pw, conn_type)
            assert data.tariff_name == "Time of Use Prime"
            assert data.tariff_utility == "SCE"
            assert data.tariff_code == "SCE-TOU-PRIME"
            assert data.tariff_currency == "USD"

    def test_not_polled_for_tedapi(self):
        pw = _make_pw()
        data = _fetch_data(pw, CONN_TYPE_TEDAPI)
        pw.get_tariff.assert_not_called()
        assert data.tariff_name is None

    def test_non_dict_tariff_leaves_fields_none(self):
        pw = _make_pw()
        pw.get_tariff.return_value = None
        data = _fetch_data(pw, CONN_TYPE_CLOUD)
        assert data.tariff_name is None
        assert data.tariff_code is None
        assert data.tariff_currency is None


class TestBuildPowerwallKwargs:
    def test_local(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_LOCAL,
            {CONF_HOST: "10.0.0.1", CONF_EMAIL: "owner@example.com", CONF_PASSWORD: "pw"},
        )
        assert kwargs == {
            "host": "10.0.0.1",
            "email": "owner@example.com",
            "password": "pw",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_tedapi(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI, {CONF_HOST: "192.168.91.1", CONF_GW_PWD: "gw"}
        )
        assert kwargs == {
            "host": "192.168.91.1",
            "gw_pwd": "gw",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_hybrid(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_HYBRID,
            {
                CONF_HOST: "h",
                CONF_EMAIL: "e@example.com",
                CONF_PASSWORD: "p",
                CONF_GW_PWD: "g",
            },
        )
        assert kwargs == {
            "host": "h",
            "email": "e@example.com",
            "password": "p",
            "gw_pwd": "g",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_tedapi_v1r_minimal(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {CONF_HOST: "h", CONF_GW_PWD: "g", CONF_RSA_KEY_PATH: "/key.pem"},
        )
        assert kwargs == {
            "host": "h",
            "gw_pwd": "g",
            "rsa_key_path": "/key.pem",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_tedapi_v1r_password_only(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {CONF_HOST: "h", CONF_PASSWORD: "customer-pw", CONF_RSA_KEY_PATH: "/key.pem"},
        )
        assert kwargs == {
            "host": "h",
            "password": "customer-pw",
            "rsa_key_path": "/key.pem",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_tedapi_v1r_both_passwords(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {
                CONF_HOST: "h",
                CONF_GW_PWD: "g",
                CONF_PASSWORD: "customer-pw",
                CONF_RSA_KEY_PATH: "/key.pem",
            },
        )
        assert kwargs["gw_pwd"] == "g"
        assert kwargs["password"] == "customer-pw"

    def test_tedapi_v1r_with_wifi_host(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {
                CONF_HOST: "h",
                CONF_GW_PWD: "g",
                CONF_RSA_KEY_PATH: "/key.pem",
                CONF_WIFI_HOST: "10.0.0.5",
            },
        )
        assert kwargs["wifi_host"] == "10.0.0.5"

    def test_cloud_minimal(self):
        kwargs = build_powerwall_kwargs(CONN_TYPE_CLOUD, {CONF_AUTHPATH: "/auth"})
        assert kwargs == {
            "cloudmode": True,
            "authpath": "/auth",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_cloud_with_siteid(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_CLOUD, {CONF_AUTHPATH: "/auth", CONF_SITEID: "123"}
        )
        assert kwargs == {
            "cloudmode": True,
            "authpath": "/auth",
            "siteid": "123",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_cloud_passes_the_email_the_auth_file_is_keyed_by(self, tmp_path):
        (tmp_path / ".pypowerwall.auth").write_text(
            json.dumps({"me@example.com": {"url": "https://auth.tesla.com/", "sso": {}}})
        )
        kwargs = build_powerwall_kwargs(CONN_TYPE_CLOUD, {CONF_AUTHPATH: str(tmp_path)})
        assert kwargs["email"] == "me@example.com"

    @pytest.mark.parametrize("contents", ["not json", "{}", "[]"])
    def test_cloud_omits_email_when_auth_file_is_unusable(self, tmp_path, contents):
        (tmp_path / ".pypowerwall.auth").write_text(contents)
        kwargs = build_powerwall_kwargs(CONN_TYPE_CLOUD, {CONF_AUTHPATH: str(tmp_path)})
        assert "email" not in kwargs

    def test_fleetapi_minimal(self):
        kwargs = build_powerwall_kwargs(CONN_TYPE_FLEETAPI, {CONF_AUTHPATH: "/auth"})
        assert kwargs == {
            "fleetapi": True,
            "cloudmode": True,
            "authpath": "/auth",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_fleetapi_with_siteid(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_FLEETAPI, {CONF_AUTHPATH: "/auth", CONF_SITEID: "456"}
        )
        assert kwargs == {
            "fleetapi": True,
            "cloudmode": True,
            "authpath": "/auth",
            "siteid": "456",
            "failover": False,
            "timeout": POWERWALL_REQUEST_TIMEOUT,
        }

    def test_v1r_with_wifi_host_keeps_library_failover_default(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {
                CONF_HOST: "h",
                CONF_GW_PWD: "g",
                CONF_RSA_KEY_PATH: "/key.pem",
                CONF_WIFI_HOST: "192.168.91.1",
            },
        )
        assert "failover" not in kwargs

    def test_v1r_without_wifi_host_disables_failover(self):
        kwargs = build_powerwall_kwargs(
            CONN_TYPE_TEDAPI_V1R,
            {CONF_HOST: "h", CONF_GW_PWD: "g", CONF_RSA_KEY_PATH: "/key.pem"},
        )
        assert kwargs["failover"] is False

    def test_unknown_conn_type_raises(self):
        with pytest.raises(ValueError):
            build_powerwall_kwargs("bogus", {})


async def test_update_data_logs_exception_before_raising_update_failed(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The underlying exception (type + message) must be preserved in the logs, not
    just the generic UpdateFailed wrapper -- otherwise an AttributeError from a
    pypowerwall API change is indistinguishable from a normal connectivity failure.
    """
    caplog.set_level(logging.DEBUG)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONN_TYPE: CONN_TYPE_TEDAPI, CONF_HOST: "192.168.91.1", CONF_GW_PWD: "secret"},
    )
    entry.add_to_hass(hass)

    pw = MagicMock()
    pw.grid_status.side_effect = AttributeError("'NoneType' object has no attribute 'foo'")

    coordinator = PowerwallDataUpdateCoordinator(hass, entry, pw, 5)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert "Error communicating with Powerwall" in caplog.text
    assert "AttributeError" in caplog.text
    assert "has no attribute 'foo'" in caplog.text


class TestCloudReconnect:
    POWERWALL = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"

    def _coordinator(self, hass: HomeAssistant, conn_type: str = CONN_TYPE_CLOUD):
        entry = MockConfigEntry(
            domain=DOMAIN, data={CONF_CONN_TYPE: conn_type, CONF_AUTHPATH: "/auth"}
        )
        entry.add_to_hass(hass)
        stale = MagicMock()
        stale.grid_status.side_effect = Exception("401 Unauthorized")
        return PowerwallDataUpdateCoordinator(hass, entry, stale, 60), stale

    async def test_failed_poll_rebuilds_the_client_from_the_auth_file(
        self, hass: HomeAssistant, freezer
    ):
        coordinator, _ = self._coordinator(hass)
        fresh = _make_pw()
        freezer.tick(CLOUD_RECONNECT_INTERVAL)
        with patch(self.POWERWALL, return_value=fresh):
            data = await coordinator._async_update_data()

        assert coordinator.pw is fresh
        assert data.din == fresh.din.return_value

    async def test_reconnects_at_most_once_per_interval(self, hass: HomeAssistant, freezer):
        coordinator, stale = self._coordinator(hass)
        broken = MagicMock()
        broken.is_connected.return_value = False
        freezer.tick(CLOUD_RECONNECT_INTERVAL)
        with patch(self.POWERWALL, return_value=broken) as powerwall:
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
            freezer.tick(CLOUD_RECONNECT_INTERVAL - 1)
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()

        assert powerwall.call_count == 1
        assert coordinator.pw is stale

    async def test_not_attempted_right_after_setup(self, hass: HomeAssistant):
        coordinator, _ = self._coordinator(hass)
        with patch(self.POWERWALL) as powerwall, pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        powerwall.assert_not_called()

    @pytest.mark.parametrize("conn_type", [CONN_TYPE_FLEETAPI, CONN_TYPE_TEDAPI])
    async def test_other_modes_keep_their_client(
        self, hass: HomeAssistant, freezer, conn_type: str
    ):
        coordinator, _ = self._coordinator(hass, conn_type)
        freezer.tick(CLOUD_RECONNECT_INTERVAL)
        with patch(self.POWERWALL) as powerwall, pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        powerwall.assert_not_called()


class TestExtractFans:
    PW3_VITALS = {
        "TEPINV--1707000-00-A--TG1": {
            "PCH_FanSpeed_A": 1395,
            "PCH_FanSpeed_B": 1397,
            "PCH_FanDuty_A": 19.1,
            "PCH_FanDuty_B": None,
        },
        "TEPOD--1707000-00-A--TG1": {"HVP_PackTempMax": 40.3},
        "TEPINV--1707000-00-A--TG2": {"PCH_FanSpeed_A": None},
    }

    def test_only_inverters_with_fan_values_are_kept(self):
        from custom_components.pypowerwall.coordinator import _extract_fans

        assert _extract_fans(self.PW3_VITALS) == {
            "TEPINV--1707000-00-A--TG1": {
                "PCH_FanSpeed_A": 1395,
                "PCH_FanSpeed_B": 1397,
                "PCH_FanDuty_A": 19.1,
                "PCH_FanDuty_B": None,
            }
        }

    def test_non_dict_vitals_yield_empty(self):
        from custom_components.pypowerwall.coordinator import _extract_fans

        assert _extract_fans(None) == {}
        assert _extract_fans("garbage") == {}


PW2_POD = "TEPOD--1092170-03-E--TG1"
PW2_POD_2 = "TEPOD--1092170-03-E--TG2"


class TestSumPodPower:
    @pytest.mark.parametrize(
        ("vitals", "expected"),
        [
            (None, None),
            ("garbage", None),
            ({}, None),
            ({PW2_POD: {"POD_available_charge_power": 7000}}, 7000.0),
            (
                {
                    PW2_POD: {"POD_available_charge_power": 7000},
                    PW2_POD_2: {"POD_available_charge_power": 0},
                    "TEPINV--x": {"POD_available_charge_power": 99},
                },
                7000.0,
            ),
            ({PW2_POD: {"POD_available_charge_power": 0}}, 0.0),
            # Powerwall 3: TEPOD blocks without the signal, or with it null
            ({PW2_POD: {"POD_nom_energy_remaining": 6000}}, None),
            ({PW2_POD: {"POD_available_charge_power": None}}, None),
            # Never a partial sum
            (
                {
                    PW2_POD: {"POD_available_charge_power": 7000},
                    PW2_POD_2: {"POD_available_charge_power": None},
                },
                None,
            ),
            ({PW2_POD: {"POD_available_charge_power": -1}}, None),
            ({PW2_POD: {"POD_available_charge_power": float("nan")}}, None),
            ({PW2_POD: {"POD_available_charge_power": True}}, None),
            ({PW2_POD: {"POD_available_charge_power": "7000"}}, None),
            ({PW2_POD: None}, None),
        ],
    )
    def test_sum(self, vitals, expected):
        assert _sum_pod_power(vitals, "POD_available_charge_power") == expected

    def test_fetch_data_reads_both_signals_from_vitals(self):
        pw = _make_pw(
            vitals={
                PW2_POD: {"POD_available_charge_power": 7000, "POD_available_dischg_power": 7000},
                PW2_POD_2: {
                    "POD_available_charge_power": 7000,
                    "POD_available_dischg_power": 8570.4,
                },
            }
        )
        data = _fetch_data(pw)
        assert data.battery_available_charge_power == 14000
        assert data.battery_available_discharge_power == 15570
        pw.vitals.assert_called_once_with()

    def test_fetch_data_without_values(self):
        data = _fetch_data(_make_pw(vitals=None))
        assert data.battery_available_charge_power is None
        assert data.battery_available_discharge_power is None


class TestConnectFailureMessage:
    @pytest.mark.parametrize(
        ("conn_type", "filename"),
        [(CONN_TYPE_CLOUD, ".pypowerwall.auth"), (CONN_TYPE_FLEETAPI, ".pypowerwall.fleetapi")],
    )
    async def test_file_based_modes_hint_at_the_auth_directory(
        self, hass: HomeAssistant, conn_type: str, filename: str
    ):
        pw = MagicMock()
        pw.is_connected.return_value = False
        target = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"
        with patch(target, return_value=pw), pytest.raises(ConfigEntryNotReady) as exc:
            await async_connect_powerwall(hass, conn_type, {CONF_AUTHPATH: "/auth"})

        assert f"({conn_type} mode)" in str(exc.value)
        assert filename in str(exc.value)
        assert "writable" in str(exc.value)

    async def test_other_modes_keep_the_plain_message(self, hass: HomeAssistant):
        pw = MagicMock()
        pw.is_connected.return_value = False
        target = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"
        with patch(target, return_value=pw), pytest.raises(ConfigEntryNotReady) as exc:
            await async_connect_powerwall(
                hass, CONN_TYPE_TEDAPI, {CONF_HOST: "h", CONF_GW_PWD: "g"}
            )

        assert str(exc.value) == "Unable to connect to Powerwall (tedapi mode)"


class TestHoldCounterJitter:
    def test_small_drop_keeps_previous_value(self):
        current = PowerwallData(home_energy_imported=17902.554, grid_energy_imported=100.0)
        _hold_counter_jitter(
            PowerwallData(home_energy_imported=17902.555, grid_energy_imported=99.5), current
        )

        assert current.home_energy_imported == 17902.555
        assert current.grid_energy_imported == 100.0

    def test_drop_beyond_jitter_passes_through(self):
        current = PowerwallData(battery_energy_imported=10.0)
        _hold_counter_jitter(PowerwallData(battery_energy_imported=10900.0), current)

        assert current.battery_energy_imported == 10.0

    @pytest.mark.parametrize(("old", "new"), [(None, 5.0), (5.0, None), (None, None)])
    def test_missing_values_are_left_alone(self, old, new):
        current = PowerwallData(solar_energy_exported=new)
        _hold_counter_jitter(PowerwallData(solar_energy_exported=old), current)

        assert current.solar_energy_exported == new

    def test_first_poll_is_unchanged(self):
        current = PowerwallData(grid_energy_exported=3.2)
        _hold_counter_jitter(None, current)

        assert current.grid_energy_exported == 3.2

    async def test_coordinator_holds_counter_across_polls(self, hass: HomeAssistant):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_CONN_TYPE: CONN_TYPE_TEDAPI, CONF_HOST: "192.168.91.1", CONF_GW_PWD: "g"},
        )
        entry.add_to_hass(hass)
        coordinator = PowerwallDataUpdateCoordinator(
            hass, entry, _make_pw(home_energy_imported_wh=17902555.0), 5
        )
        await coordinator.async_refresh()
        coordinator.pw = _make_pw(home_energy_imported_wh=17902554.0)
        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert coordinator.data.home_energy_imported == 17902.555


class TestExtractNetwork:
    def test_keeps_the_known_interfaces(self):
        wifi = {"active_route": True}
        status = {"wifi": wifi, "eth": None, "wifi_config": {"ssid": "x"}}
        assert _extract_network(status) == {"wifi": wifi}

    @pytest.mark.parametrize("status", [None, "{}", {}, {"eth": None}])
    def test_nothing_usable_is_none(self, status):
        assert _extract_network(status) is None


class TestNetworkStatus:
    WIFI = {"wifi": {"enabled": True, "active_route": True, "signal_strength_percent": 60}}

    def _coordinator(self, hass: HomeAssistant, conn_type: str = CONN_TYPE_TEDAPI_V1R, **pw):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_CONN_TYPE: conn_type})
        entry.add_to_hass(hass)
        client = _make_pw()
        client.network_status.configure_mock(**pw)
        return PowerwallDataUpdateCoordinator(hass, entry, client, 5), client

    @pytest.mark.parametrize(
        "conn_type", [CONN_TYPE_TEDAPI, CONN_TYPE_HYBRID, CONN_TYPE_TEDAPI_V1R]
    )
    async def test_read_in_tedapi_modes(self, hass: HomeAssistant, conn_type: str):
        coordinator, client = self._coordinator(hass, conn_type, return_value=self.WIFI)
        data = await coordinator._async_update_data()

        assert data.network == self.WIFI
        client.network_status.assert_called_once_with()

    @pytest.mark.parametrize("conn_type", [CONN_TYPE_LOCAL, CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI])
    async def test_not_read_in_other_modes(self, hass: HomeAssistant, conn_type: str):
        coordinator, client = self._coordinator(hass, conn_type, return_value=self.WIFI)
        data = await coordinator._async_update_data()

        assert data.network is None
        client.network_status.assert_not_called()

    async def test_read_once_per_interval_and_kept_between(self, hass: HomeAssistant, freezer):
        coordinator, client = self._coordinator(hass, return_value=self.WIFI)
        await coordinator._async_update_data()
        freezer.tick(NETWORK_STATUS_INTERVAL - 1)
        data = await coordinator._async_update_data()

        assert data.network == self.WIFI
        assert client.network_status.call_count == 1

        freezer.tick(1)
        await coordinator._async_update_data()
        assert client.network_status.call_count == 2

    async def test_failure_clears_it_without_failing_the_poll(self, hass: HomeAssistant, freezer):
        coordinator, client = self._coordinator(hass, return_value=self.WIFI)
        await coordinator._async_update_data()
        client.network_status.side_effect = Exception("timeout")
        freezer.tick(NETWORK_STATUS_INTERVAL)
        data = await coordinator._async_update_data()

        assert data.network is None
        assert data.din is not None

    async def test_stops_asking_when_it_never_answers(self, hass: HomeAssistant, freezer):
        coordinator, client = self._coordinator(hass, return_value=None)
        for _ in range(NETWORK_STATUS_MAX_MISSES + 2):
            await coordinator._async_update_data()
            freezer.tick(NETWORK_STATUS_INTERVAL)

        assert client.network_status.call_count == NETWORK_STATUS_MAX_MISSES

    async def test_keeps_asking_after_it_has_answered(self, hass: HomeAssistant, freezer):
        coordinator, client = self._coordinator(hass, return_value=self.WIFI)
        await coordinator._async_update_data()
        client.network_status.return_value = None
        for _ in range(NETWORK_STATUS_MAX_MISSES + 2):
            freezer.tick(NETWORK_STATUS_INTERVAL)
            await coordinator._async_update_data()

        assert client.network_status.call_count == NETWORK_STATUS_MAX_MISSES + 3
