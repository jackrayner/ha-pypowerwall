import math
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import make_fake_pw
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pypowerwall.cloud_energy import (
    CloudEnergyError,
    fetch_lifetime_energy,
    summarize_lifetime_energy,
)
from custom_components.pypowerwall.const import (
    CLOUD_ENERGY_REFRESH_INTERVAL,
    CLOUD_ENERGY_RETRY_INTERVAL,
    CLOUD_ENERGY_TIMEOUT,
    CONF_AUTHPATH,
    CONF_CONN_TYPE,
    CONF_GW_PWD,
    CONN_TYPE_CLOUD,
    CONN_TYPE_FLEETAPI,
    CONN_TYPE_TEDAPI,
    DOMAIN,
)
from custom_components.pypowerwall.coordinator import PowerwallDataUpdateCoordinator

BUCKET = {
    "grid_energy_imported": 1000,
    "grid_energy_exported_from_solar": 300,
    "grid_energy_exported_from_battery": 200,
    "solar_energy_exported": 4000,
    "battery_energy_imported_from_grid": 100,
    "battery_energy_imported_from_solar": 900,
    "battery_energy_exported": 800,
    "consumer_energy_imported_from_grid": 1000,
    "consumer_energy_imported_from_solar": 2800,
    "consumer_energy_imported_from_battery": 800,
}
BUCKET_KWH = {
    "grid_energy_imported": 1.0,
    "grid_energy_exported": 0.5,
    "solar_energy_exported": 4.0,
    "battery_energy_imported": 1.0,
    "battery_energy_exported": 0.8,
    "home_energy_imported": 4.6,
}


def _history(*rows):
    return {"time_series": list(rows)}


class TestSummarize:
    def test_sums_buckets_into_kwh(self):
        assert summarize_lifetime_energy(_history(BUCKET, BUCKET)) == {
            name: round(value * 2, 3) for name, value in BUCKET_KWH.items()
        }

    def test_total_aliases_used_when_components_absent(self):
        row = {
            "grid_energy_imported": 1000,
            "total_grid_energy_exported": 500,
            "total_solar_generation": 4000,
            "total_battery_charge": 1000,
            "total_battery_discharge": 800,
            "total_home_usage": 4600,
        }
        assert summarize_lifetime_energy(_history(row)) == BUCKET_KWH

    def test_components_win_over_total_and_are_not_added_to_it(self):
        row = BUCKET | {"total_grid_energy_exported": 99999, "total_home_usage": 99999}
        totals = summarize_lifetime_energy(_history(row))
        assert totals["grid_energy_exported"] == 0.5
        assert totals["home_energy_imported"] == 4.6

    def test_invalid_component_falls_back_to_total(self):
        row = BUCKET | {
            "grid_energy_exported_from_battery": None,
            "total_grid_energy_exported": 700,
        }
        assert summarize_lifetime_energy(_history(row))["grid_energy_exported"] == 0.7

    @pytest.mark.parametrize("bad", [None, "12", True, math.nan, math.inf])
    def test_counter_with_an_unusable_bucket_is_dropped(self, bad):
        totals = summarize_lifetime_energy(
            _history(BUCKET, BUCKET | {"solar_energy_exported": bad})
        )
        assert "solar_energy_exported" not in totals
        assert totals["grid_energy_imported"] == 2.0

    def test_counter_missing_from_some_buckets_still_sums(self):
        totals = summarize_lifetime_energy(_history(BUCKET, {"grid_energy_imported": 500}))
        assert totals["grid_energy_imported"] == 1.5
        assert totals["solar_energy_exported"] == 4.0

    @pytest.mark.parametrize(
        "history",
        [
            None,
            [],
            {},
            {"time_series": []},
            {"time_series": "x"},
            {"time_series": [BUCKET, "x"]},
            {"time_series": [{"unrelated": 1}]},
            {"time_series": [{"grid_energy_imported": 0, "solar_energy_exported": 0}]},
        ],
    )
    def test_unusable_history_is_rejected(self, history):
        with pytest.raises(CloudEnergyError):
            summarize_lifetime_energy(history)


class TestFetch:
    def test_cloud_client(self):
        history = MagicMock(return_value=_history(BUCKET))
        pw = SimpleNamespace(client=SimpleNamespace(get_calendar_history=history))
        assert fetch_lifetime_energy(pw, 15) == BUCKET_KWH
        history.assert_called_once_with(kind="energy", duration="lifetime", timeout=15)

    def test_fleetapi_client(self):
        history = MagicMock(return_value=_history(BUCKET))
        pw = SimpleNamespace(
            client=SimpleNamespace(fleet=SimpleNamespace(get_calendar_history=history))
        )
        assert fetch_lifetime_energy(pw, 15) == BUCKET_KWH

    def test_no_history_method(self):
        with pytest.raises(CloudEnergyError):
            fetch_lifetime_energy(SimpleNamespace(client=SimpleNamespace()), 15)

    @pytest.mark.parametrize("outcome", [None, OSError("timed out")])
    def test_failed_request(self, outcome):
        history = MagicMock(return_value=None, side_effect=outcome)
        pw = SimpleNamespace(client=SimpleNamespace(get_calendar_history=history))
        with pytest.raises(CloudEnergyError):
            fetch_lifetime_energy(pw, 15)


def _cloud_pw(*rows):
    # Cloud/FleetAPI aggregates carry zeroed lifetime counters.
    pw = make_fake_pw(
        **{
            f"{meter}_energy_{direction}_wh": 0
            for meter in ("grid", "solar", "battery", "home")
            for direction in ("imported", "exported")
        }
    )
    pw.client = SimpleNamespace(get_calendar_history=MagicMock(return_value=_history(*rows)))
    return pw


def _coordinator(hass: HomeAssistant, pw, conn_type=CONN_TYPE_CLOUD):
    data = {CONF_CONN_TYPE: conn_type, CONF_AUTHPATH: "/auth"}
    if conn_type == CONN_TYPE_TEDAPI:
        data = {CONF_CONN_TYPE: conn_type, "host": "192.168.91.1", CONF_GW_PWD: "x"}
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return PowerwallDataUpdateCoordinator(hass, entry, pw, 60)


class TestCoordinator:
    @pytest.mark.parametrize("conn_type", [CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI])
    async def test_fills_lifetime_counters(self, hass: HomeAssistant, conn_type):
        pw = _cloud_pw(BUCKET)
        coordinator = _coordinator(hass, pw, conn_type)
        data = await coordinator._async_update_data()
        for name, value in BUCKET_KWH.items():
            assert getattr(data, name) == value
        pw.client.get_calendar_history.assert_called_once_with(
            kind="energy", duration="lifetime", timeout=CLOUD_ENERGY_TIMEOUT
        )

    async def test_refreshes_hourly_and_keeps_totals_between(self, hass: HomeAssistant, freezer):
        pw = _cloud_pw(BUCKET)
        coordinator = _coordinator(hass, pw)
        await coordinator._async_update_data()
        pw.client.get_calendar_history.return_value = _history(BUCKET, BUCKET)

        freezer.tick(CLOUD_ENERGY_REFRESH_INTERVAL - 1)
        data = await coordinator._async_update_data()
        assert data.grid_energy_imported == 1.0
        assert pw.client.get_calendar_history.call_count == 1

        freezer.tick(1)
        data = await coordinator._async_update_data()
        assert data.grid_energy_imported == 2.0
        assert pw.client.get_calendar_history.call_count == 2

    async def test_counters_never_go_backwards(self, hass: HomeAssistant, freezer):
        pw = _cloud_pw(BUCKET, BUCKET)
        coordinator = _coordinator(hass, pw)
        await coordinator._async_update_data()
        lower = BUCKET | {"grid_energy_imported": 0}
        pw.client.get_calendar_history.return_value = _history(
            lower, BUCKET | {"solar_energy_exported": 9000}
        )
        freezer.tick(CLOUD_ENERGY_REFRESH_INTERVAL)
        data = await coordinator._async_update_data()
        assert data.grid_energy_imported == 2.0
        assert data.solar_energy_exported == 13.0

    async def test_failure_keeps_totals_and_retries_sooner(self, hass, freezer, caplog):
        pw = _cloud_pw(BUCKET)
        coordinator = _coordinator(hass, pw)
        await coordinator._async_update_data()

        pw.client.get_calendar_history.side_effect = OSError("timed out")
        freezer.tick(CLOUD_ENERGY_REFRESH_INTERVAL)
        data = await coordinator._async_update_data()
        assert data.grid_energy_imported == 1.0
        assert "Could not read lifetime energy from Tesla" in caplog.text

        pw.client.get_calendar_history.side_effect = None
        pw.client.get_calendar_history.return_value = _history(BUCKET, BUCKET)
        freezer.tick(CLOUD_ENERGY_RETRY_INTERVAL - 1)
        await coordinator._async_update_data()
        assert pw.client.get_calendar_history.call_count == 2
        freezer.tick(1)
        data = await coordinator._async_update_data()
        assert pw.client.get_calendar_history.call_count == 3
        assert data.grid_energy_imported == 2.0

    async def test_first_failure_leaves_counters_unknown(self, hass: HomeAssistant):
        pw = _cloud_pw()
        pw.client.get_calendar_history.return_value = None
        data = await _coordinator(hass, pw)._async_update_data()
        assert data.din is not None
        assert data.grid_energy_imported is None

    async def test_lan_modes_never_ask_the_cloud(self, hass: HomeAssistant):
        pw = make_fake_pw()
        pw.client = SimpleNamespace(get_calendar_history=MagicMock())
        data = await _coordinator(hass, pw, CONN_TYPE_TEDAPI)._async_update_data()
        pw.client.get_calendar_history.assert_not_called()
        assert data.grid_energy_imported == 2.0
