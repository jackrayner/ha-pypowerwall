from unittest.mock import MagicMock

DIN = "1232100-00-E--TG123456789ABC"


def _interface(active_route: bool, signal: int, state: str = "INVALID") -> dict:
    return {
        "enabled": True,
        "active_route": active_route,
        "connected_physical": True,
        "connected_internet": True,
        "connected_tesla": True,
        "signal_strength_percent": signal,
        "rssi": None,
        "snr": None,
        "device_state": f"NETWORK_DEVICE_STATE_{state}",
        "device_state_reason": f"NETWORK_DEVICE_STATE_REASON_{state}",
    }


# network_status() as a Powerwall 3 (firmware 26.34.3) answered it over v1r: wired,
# with Wi-Fi and cellular up as standby links. Ethernet reports a 0 % signal.
NETWORK_STATUS = {
    "eth": _interface(True, 0),
    "wifi": {
        **_interface(False, 55, "READY"),
        "device_state_reason": "NETWORK_DEVICE_STATE_REASON_NONE",
    },
    "gsm": _interface(False, 80),
}


def make_fake_pw(**overrides) -> MagicMock:
    """A fully-stubbed pypowerwall.Powerwall double.

    Creating a config entry via the config flow triggers a real integration
    setup (DataUpdateCoordinator + platforms), so every method the
    coordinator calls must return a JSON-serializable value rather than an
    auto-generated MagicMock, or Home Assistant's storage layer blows up
    trying to persist the device/entity registries.
    """
    pw = MagicMock()
    pw.is_connected.return_value = overrides.get("connected", True)
    pw.din.return_value = overrides.get("din", DIN)
    pw.site_name.return_value = overrides.get("site_name", "Home")
    pw.version.return_value = overrides.get("version", "24.4.0")
    pw.uptime.return_value = overrides.get("uptime", "1:00:00")
    pw.grid_status.return_value = overrides.get("grid_status", "UP")
    level = overrides.get("battery_level", 42.0)
    level_app = overrides.get("battery_level_app", 45.0)
    pw.level.side_effect = lambda scale=False: level_app if scale else level
    pw.get_reserve.return_value = overrides.get("battery_reserve", 20.0)
    pw.get_mode.return_value = overrides.get("battery_mode", "self_consumption")
    pw.get_time_remaining.return_value = overrides.get("backup_time_remaining", 10.0)
    grid_power = overrides.get("grid_power", 100.0)
    grid_meter = {
        "instant_power": grid_power,
        "energy_imported": overrides.get("grid_energy_imported_wh", 2000.0),
        "energy_exported": overrides.get("grid_energy_exported_wh", 1000.0),
    }
    pw.grid.side_effect = lambda verbose=False, m=grid_meter: m if verbose else m["instant_power"]
    solar_power = overrides.get("solar_power", 500.0)
    solar_meter = {
        "instant_power": solar_power,
        "energy_imported": overrides.get("solar_energy_imported_wh", 0),
        "energy_exported": overrides.get("solar_energy_exported_wh", 4000.0),
    }
    pw.solar.side_effect = lambda verbose=False, m=solar_meter: m if verbose else m["instant_power"]
    battery_power = overrides.get("battery_power", -50.0)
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
    home_power = overrides.get("home_power", 550.0)
    home_meter = {
        "instant_power": home_power,
        "energy_imported": overrides.get("home_energy_imported_wh", 6000.0),
        "energy_exported": overrides.get("home_energy_exported_wh", 0),
    }
    pw.home.side_effect = lambda verbose=False, m=home_meter: m if verbose else m["instant_power"]
    pw.temps.return_value = overrides.get("temps", {"TETHC--1": 25.0})
    pw.vitals.return_value = overrides.get("vitals")
    pw.alerts.return_value = overrides.get("alerts", [])
    pw.get_grid_charging.return_value = overrides.get("grid_charging", True)
    pw.get_grid_export.return_value = overrides.get("grid_export", "battery_ok")
    pw.schedule_max_backup.return_value = {"result": "ok"}
    pw.cancel_max_backup.return_value = {"result": "ok"}
    pw.dispatch_battery_power.side_effect = lambda power, duration: {
        "power_watts": float(power),
        "duration_seconds": duration,
    }
    pw.resume_battery_operation.return_value = {"resume_battery_operation": True}
    pw.go_off_grid.return_value = {"result": "ok"}
    pw.authorized_clients.return_value = {
        "clients": [
            {"fingerprint": "1a2b3c4d5e6f", "state": "VERIFIED", "current_key": True},
            {"fingerprint": "9f8e7d6c5b4a", "state": "PENDING_VERIFICATION", "current_key": False},
        ],
        "enable_line_switch_off": False,
    }
    pw.remove_authorized_client.return_value = True
    pw.reconnect_grid.return_value = {"result": "ok"}
    pw.network_status.return_value = overrides.get("network_status", NETWORK_STATUS)
    return pw
