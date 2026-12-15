from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from conftest import DIN, make_fake_pw
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pypowerwall.const import (
    CONF_AUTHPATH,
    CONF_CONN_TYPE,
    CONF_GW_PWD,
    CONF_RSA_KEY_PATH,
    CONN_TYPE_CLOUD,
    CONN_TYPE_TEDAPI,
    CONN_TYPE_TEDAPI_V1R,
    DOMAIN,
)

CONNECT_TARGET = "custom_components.pypowerwall.coordinator.pypowerwall.Powerwall"
ENTRY_DATA = {CONF_CONN_TYPE: CONN_TYPE_TEDAPI, "host": "192.168.91.1", CONF_GW_PWD: "secret"}
CLOUD_ENTRY_DATA = {CONF_CONN_TYPE: CONN_TYPE_CLOUD, CONF_AUTHPATH: "/auth"}
V1R_ENTRY_DATA = {
    CONF_CONN_TYPE: CONN_TYPE_TEDAPI_V1R,
    "host": "192.168.91.1",
    CONF_GW_PWD: "secret",
    CONF_RSA_KEY_PATH: "/key.pem",
}


V1R_SERVICE_DATA = {
    "schedule_max_backup": {"duration_seconds": 1800},
    "cancel_max_backup": {},
    "dispatch_battery_power": {"power_watts": 1000, "duration_seconds": 30},
    "resume_battery_operation": {},
    "remove_authorized_client": {"public_key": "9f8e7d6c"},
}
V1R_SERVICES = list(V1R_SERVICE_DATA)


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{DIN}_{unique_id}")
    assert entity_id is not None, f"no {platform} entity registered for unique_id {unique_id}"
    return entity_id


async def _setup_entry(
    hass: HomeAssistant, pw, data: dict[str, object] = ENTRY_DATA
) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=data)
    entry.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_reserve_number_reflects_state_and_writes_through(hass: HomeAssistant) -> None:
    pw = make_fake_pw(battery_reserve=20.0)
    await _setup_entry(hass, pw)

    entity_id = _entity_id(hass, "number", "battery_reserve")
    state = hass.states.get(entity_id)
    assert float(state.state) == 20.0

    pw.get_reserve.return_value = 35.0
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 35}, blocking=True
    )
    await hass.async_block_till_done()

    pw.set_reserve.assert_called_once_with(35)
    state = hass.states.get(entity_id)
    assert float(state.state) == 35.0


async def test_mode_select_reflects_state_and_writes_through(hass: HomeAssistant) -> None:
    pw = make_fake_pw(battery_mode="self_consumption")
    await _setup_entry(hass, pw)

    entity_id = _entity_id(hass, "select", "battery_mode")
    state = hass.states.get(entity_id)
    assert state.state == "self_consumption"
    assert set(state.attributes["options"]) == {"self_consumption", "backup", "autonomous"}

    pw.get_mode.return_value = "backup"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "backup"}, blocking=True
    )
    await hass.async_block_till_done()

    pw.set_mode.assert_called_once_with("backup")
    state = hass.states.get(entity_id)
    assert state.state == "backup"


async def test_tedapi_entry_has_no_cloud_only_entities_or_v1r_services(
    hass: HomeAssistant,
) -> None:
    """Plain TEDAPI mode can't write grid charging/export or run v1r backup actions."""
    pw = make_fake_pw()
    await _setup_entry(hass, pw)

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, f"{DIN}_grid_charging") is None
    assert registry.async_get_entity_id("select", DOMAIN, f"{DIN}_grid_export") is None
    assert not hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert not hass.services.has_service(DOMAIN, "cancel_max_backup")

    # go_off_grid/reconnect_grid are only implemented by pypowerwall's TEDAPI v1r
    # backend (see GRID_ISLANDING_CONN_TYPES), so plain (non-v1r) TEDAPI mode must
    # not get these buttons.
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_reconnect_grid") is None
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_go_off_grid") is None


async def test_tedapi_entry_shows_grid_settings_read_only(hass: HomeAssistant) -> None:
    """Plain TEDAPI can read grid charging/export from the gateway's config but not write them."""
    pw = make_fake_pw(grid_charging=False, grid_export="pv_only")
    entry = await _setup_entry(hass, pw)

    charging = _entity_id(hass, "binary_sensor", "grid_charging")
    export = _entity_id(hass, "sensor", "grid_export")
    assert hass.states.get(charging).state == "off"
    assert hass.states.get(export).state == "pv_only"
    assert hass.states.get(export).attributes["options"] == ["battery_ok", "pv_only", "never"]

    pw.get_grid_charging.return_value = True
    pw.get_grid_export.return_value = "never"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(charging).state == "on"
    assert hass.states.get(export).state == "never"


@pytest.mark.parametrize("data", [V1R_ENTRY_DATA, CLOUD_ENTRY_DATA])
async def test_writable_entries_have_no_read_only_grid_settings(hass, data):
    await _setup_entry(hass, make_fake_pw(), data)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_grid_charging") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_grid_export") is None
    assert registry.async_get_entity_id("switch", DOMAIN, f"{DIN}_grid_charging") is not None
    assert registry.async_get_entity_id("select", DOMAIN, f"{DIN}_grid_export") is not None


async def test_grid_charging_switch_reflects_state_and_writes_through(
    hass: HomeAssistant,
) -> None:
    pw = make_fake_pw(grid_charging=True)
    await _setup_entry(hass, pw, CLOUD_ENTRY_DATA)

    entity_id = _entity_id(hass, "switch", "grid_charging")
    state = hass.states.get(entity_id)
    assert state.state == "on"

    pw.get_grid_charging.return_value = False
    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()

    pw.set_grid_charging.assert_called_once_with(False)
    state = hass.states.get(entity_id)
    assert state.state == "off"


async def test_grid_export_select_reflects_state_and_writes_through(
    hass: HomeAssistant,
) -> None:
    pw = make_fake_pw(grid_export="battery_ok")
    await _setup_entry(hass, pw, CLOUD_ENTRY_DATA)

    entity_id = _entity_id(hass, "select", "grid_export")
    state = hass.states.get(entity_id)
    assert state.state == "battery_ok"
    assert set(state.attributes["options"]) == {"battery_ok", "pv_only", "never"}

    pw.get_grid_export.return_value = "pv_only"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "pv_only"}, blocking=True
    )
    await hass.async_block_till_done()

    pw.set_grid_export.assert_called_once_with("pv_only")
    state = hass.states.get(entity_id)
    assert state.state == "pv_only"


async def test_cloud_entry_has_no_v1r_services(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    await _setup_entry(hass, pw, CLOUD_ENTRY_DATA)

    assert not hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert not hass.services.has_service(DOMAIN, "cancel_max_backup")

    # Cloud mode doesn't support go_off_grid/reconnect_grid either -- only TEDAPI
    # v1r mode does (see GRID_ISLANDING_CONN_TYPES).
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_reconnect_grid") is None
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_go_off_grid") is None


async def test_v1r_entry_registers_and_calls_max_backup_services(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    assert hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert hass.services.has_service(DOMAIN, "cancel_max_backup")

    await hass.services.async_call(
        DOMAIN, "schedule_max_backup", {"duration_seconds": 3600}, blocking=True
    )
    await hass.async_block_till_done()
    pw.schedule_max_backup.assert_called_once_with(3600)

    await hass.services.async_call(DOMAIN, "cancel_max_backup", {}, blocking=True)
    await hass.async_block_till_done()
    pw.cancel_max_backup.assert_called_once_with()


async def test_two_v1r_entries_unloading_one_keeps_services_for_the_other(
    hass: HomeAssistant,
) -> None:
    """Regression test: unloading one of several v1r entries must not kill the
    domain-scoped services for the v1r entries that are still loaded.
    """
    din_a = DIN
    din_b = "9999999-00-E--TG987654321XYZ"

    pw_a = make_fake_pw(din=din_a)
    pw_b = make_fake_pw(din=din_b)

    entry_a = MockConfigEntry(domain=DOMAIN, unique_id=din_a, data=V1R_ENTRY_DATA)
    entry_a.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw_a):
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()

    entry_b = MockConfigEntry(domain=DOMAIN, unique_id=din_b, data=V1R_ENTRY_DATA)
    entry_b.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw_b):
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert hass.services.has_service(DOMAIN, "cancel_max_backup")

    # Unload entry_b. Entry_a is still loaded, so the services must survive and
    # fall back to it as the sole remaining v1r entry.
    assert await hass.config_entries.async_unload(entry_b.entry_id)
    await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert hass.services.has_service(DOMAIN, "cancel_max_backup")

    await hass.services.async_call(
        DOMAIN, "schedule_max_backup", {"duration_seconds": 1800}, blocking=True
    )
    await hass.async_block_till_done()
    pw_a.schedule_max_backup.assert_called_once_with(1800)
    pw_b.schedule_max_backup.assert_not_called()

    # Now unload the last remaining v1r entry -- the services should finally go away.
    assert await hass.config_entries.async_unload(entry_a.entry_id)
    await hass.async_block_till_done()

    assert not hass.services.has_service(DOMAIN, "schedule_max_backup")
    assert not hass.services.has_service(DOMAIN, "cancel_max_backup")


async def test_schedule_max_backup_defaults_duration_to_7200(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    await hass.services.async_call(DOMAIN, "schedule_max_backup", {}, blocking=True)
    await hass.async_block_till_done()

    pw.schedule_max_backup.assert_called_once_with(7200)


@pytest.mark.parametrize("power", [-1000, 0, 1000, 12.5])
@pytest.mark.parametrize("duration", [1, 30.0, 86400])
async def test_dispatch_battery_power_returns_ack_and_refreshes(hass, power, duration):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    pw.battery.side_effect = lambda verbose=False: {"instant_power": 321} if verbose else 321

    response = await hass.services.async_call(
        DOMAIN,
        "dispatch_battery_power",
        {"power_watts": power, "duration_seconds": duration},
        blocking=True,
        return_response=True,
    )
    pw.dispatch_battery_power.assert_called_once_with(power, int(duration))
    assert type(pw.dispatch_battery_power.call_args.args[1]) is int
    pw.resume_battery_operation.assert_not_called()
    assert response == {"power_watts": power, "duration_seconds": duration}
    assert type(response["power_watts"]) is float
    assert hass.states.get(_entity_id(hass, "sensor", "battery_power")).state == "321"
    pw.set_reserve.assert_not_called()
    pw.set_mode.assert_not_called()
    pw.cancel_max_backup.assert_not_called()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"power_watts": 1000},
        {"duration_seconds": 30},
        *(
            {"power_watts": value, "duration_seconds": 30}
            for value in (
                True,
                False,
                "1000",
                None,
                float("nan"),
                float("inf"),
                -float("inf"),
                10**1000,
                10**300,
                50_000.5,
                -50_001,
            )
        ),
        *(
            {"power_watts": 1000, "duration_seconds": value}
            for value in (True, False, "30", None, 0, -1, 86401.0, 30.5, float("nan"), float("inf"))
        ),
    ],
)
async def test_invalid_dispatch_rejected_before_command(hass, data):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "dispatch_battery_power", data, blocking=True)
    pw.dispatch_battery_power.assert_not_called()
    pw.resume_battery_operation.assert_not_called()


@pytest.mark.parametrize("service", ["dispatch_battery_power", "resume_battery_operation"])
@pytest.mark.parametrize("failure", [None, OSError("offline")])
async def test_battery_command_failure_is_reported(hass, service, failure, caplog):
    pw = make_fake_pw()
    entry = await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    method = getattr(pw, service)
    method.side_effect = failure
    method.return_value = None
    data = (
        {"power_watts": 1000, "duration_seconds": 30} if service == "dispatch_battery_power" else {}
    )
    with patch.object(
        entry.runtime_data, "async_request_refresh", new_callable=AsyncMock
    ) as refresh:
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
        assert error.value.translation_key == "battery_dispatch_failed"
        refresh.assert_not_called()
    method.assert_called_once()
    if failure is not None:
        assert f"Powerwall action {service} failed" in caplog.text
        assert "OSError: offline" in caplog.text


async def test_resume_uses_current_client_and_refreshes(hass):
    old_pw = make_fake_pw()
    entry = await _setup_entry(hass, old_pw, V1R_ENTRY_DATA)
    new_pw = make_fake_pw(battery_power=75)
    entry.runtime_data.pw = new_pw
    response = await hass.services.async_call(
        DOMAIN, "resume_battery_operation", {}, blocking=True, return_response=True
    )
    assert response == {"resume_battery_operation": True}
    old_pw.resume_battery_operation.assert_not_called()
    new_pw.resume_battery_operation.assert_called_once_with()
    new_pw.cancel_max_backup.assert_not_called()
    assert hass.states.get(_entity_id(hass, "sensor", "battery_power")).state == "75"


@pytest.mark.parametrize("data", [ENTRY_DATA, CLOUD_ENTRY_DATA])
async def test_battery_dispatch_services_are_v1r_only(hass, data):
    await _setup_entry(hass, make_fake_pw(), data)
    assert not hass.services.has_service(DOMAIN, "dispatch_battery_power")
    assert not hass.services.has_service(DOMAIN, "resume_battery_operation")


@pytest.mark.parametrize("power", [-50_000, 50_000])
async def test_dispatch_accepts_power_limit(hass, power):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    await hass.services.async_call(
        DOMAIN,
        "dispatch_battery_power",
        {"power_watts": power, "duration_seconds": 30},
        blocking=True,
    )
    pw.dispatch_battery_power.assert_called_once_with(power, 30)


async def test_library_validation_error_is_reported_as_invalid_input(hass, caplog):
    pw = make_fake_pw()
    entry = await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    pw.dispatch_battery_power.side_effect = ValueError("duration_seconds too long")
    with patch.object(
        entry.runtime_data, "async_request_refresh", new_callable=AsyncMock
    ) as refresh:
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(
                DOMAIN,
                "dispatch_battery_power",
                {"power_watts": 1000, "duration_seconds": 30},
                blocking=True,
            )
        refresh.assert_not_called()
    assert error.value.translation_key == "battery_dispatch_invalid"
    assert error.value.translation_placeholders == {"error": "duration_seconds too long"}
    assert "Powerwall action dispatch_battery_power failed" not in caplog.text


async def test_resume_value_error_is_reported_as_failure(hass):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    pw.resume_battery_operation.side_effect = ValueError("bad response")
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, "resume_battery_operation", {}, blocking=True)
    assert not isinstance(error.value, ServiceValidationError)
    assert error.value.translation_key == "battery_dispatch_failed"


@pytest.mark.parametrize("service", V1R_SERVICES)
async def test_empty_config_entry_id_uses_sole_entry(hass, service):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    await hass.services.async_call(
        DOMAIN, service, V1R_SERVICE_DATA[service] | {"config_entry_id": ""}, blocking=True
    )
    getattr(pw, service).assert_called_once()


@pytest.mark.parametrize("service", V1R_SERVICES)
async def test_non_v1r_target_is_rejected(hass, service):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    cloud_entry = MockConfigEntry(domain=DOMAIN, unique_id="CLOUD", data=CLOUD_ENTRY_DATA)
    cloud_entry.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=make_fake_pw(din="CLOUD")):
        assert await hass.config_entries.async_setup(cloud_entry.entry_id)
        await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            service,
            V1R_SERVICE_DATA[service] | {"config_entry_id": cloud_entry.entry_id},
            blocking=True,
        )
    assert error.value.translation_key == "invalid_target"
    getattr(pw, service).assert_not_called()


@pytest.mark.parametrize("service", V1R_SERVICES)
async def test_v1r_target_selection_and_unload(hass, service):
    pw_a, pw_b = make_fake_pw(), make_fake_pw(din="SECOND_DIN")
    entry_a = await _setup_entry(hass, pw_a, V1R_ENTRY_DATA)
    entry_b = MockConfigEntry(domain=DOMAIN, unique_id="SECOND_DIN", data=V1R_ENTRY_DATA)
    entry_b.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw_b):
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()

    data = V1R_SERVICE_DATA[service]
    for target, translation_key in (
        ({}, "target_required"),
        ({"config_entry_id": "missing"}, "invalid_target"),
    ):
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(DOMAIN, service, data | target, blocking=True)
        assert error.value.translation_key == translation_key
    getattr(pw_a, service).assert_not_called()
    getattr(pw_b, service).assert_not_called()

    await hass.services.async_call(
        DOMAIN, service, data | {"config_entry_id": entry_a.entry_id}, blocking=True
    )
    getattr(pw_a, service).assert_called_once()
    getattr(pw_b, service).assert_not_called()

    assert await hass.config_entries.async_unload(entry_a.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, service, data | {"config_entry_id": entry_a.entry_id}, blocking=True
        )
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    getattr(pw_b, service).assert_called_once()

    assert await hass.config_entries.async_unload(entry_b.entry_id)
    await hass.async_block_till_done()
    for name in V1R_SERVICES:
        assert not hass.services.has_service(DOMAIN, name)


@pytest.mark.parametrize("details", [None, False, True])
async def test_list_authorized_clients_returns_fresh_list(hass, details):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    data = {} if details is None else {"details": details}
    response = await hass.services.async_call(
        DOMAIN, "list_authorized_clients", data, blocking=True, return_response=True
    )
    assert response == pw.authorized_clients.return_value
    pw.authorized_clients.assert_called_once_with(details=bool(details), force=True)


async def test_list_authorized_clients_requires_response(hass):
    await _setup_entry(hass, make_fake_pw(), V1R_ENTRY_DATA)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "list_authorized_clients", {}, blocking=True)


@pytest.mark.parametrize("failure", [None, OSError("offline")])
async def test_list_authorized_clients_failure_is_reported(hass, failure, caplog):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    pw.authorized_clients.side_effect = failure
    pw.authorized_clients.return_value = None
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            DOMAIN, "list_authorized_clients", {}, blocking=True, return_response=True
        )
    assert error.value.translation_key == "authorized_clients_failed"
    if failure is not None:
        assert "OSError: offline" in caplog.text


async def test_list_authorized_clients_targets_selected_entry(hass):
    pw_a, pw_b = make_fake_pw(), make_fake_pw(din="SECOND_DIN")
    await _setup_entry(hass, pw_a, V1R_ENTRY_DATA)
    entry_b = MockConfigEntry(domain=DOMAIN, unique_id="SECOND_DIN", data=V1R_ENTRY_DATA)
    entry_b.add_to_hass(hass)
    with patch(CONNECT_TARGET, return_value=pw_b):
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN, "list_authorized_clients", {}, blocking=True, return_response=True
        )
    assert error.value.translation_key == "target_required"
    await hass.services.async_call(
        DOMAIN,
        "list_authorized_clients",
        {"config_entry_id": entry_b.entry_id},
        blocking=True,
        return_response=True,
    )
    pw_a.authorized_clients.assert_not_called()
    pw_b.authorized_clients.assert_called_once()


@pytest.mark.parametrize("data", [ENTRY_DATA, CLOUD_ENTRY_DATA])
async def test_authorized_client_services_are_v1r_only(hass, data):
    await _setup_entry(hass, make_fake_pw(), data)
    assert not hass.services.has_service(DOMAIN, "list_authorized_clients")
    assert not hass.services.has_service(DOMAIN, "remove_authorized_client")


async def test_authorized_client_services_removed_with_last_v1r_entry(hass):
    entry = await _setup_entry(hass, make_fake_pw(), V1R_ENTRY_DATA)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, "list_authorized_clients")
    assert not hass.services.has_service(DOMAIN, "remove_authorized_client")


async def test_remove_authorized_client_never_allows_current_key(hass):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    await hass.services.async_call(
        DOMAIN, "remove_authorized_client", {"public_key": "  9f8e7d6c  "}, blocking=True
    )
    pw.remove_authorized_client.assert_called_once_with("9f8e7d6c")


@pytest.mark.parametrize("public_key", ["", "9f8e7d6", "   9f8e   ", None, 12345678])
async def test_remove_authorized_client_rejects_short_or_bad_key(hass, public_key):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "remove_authorized_client", {"public_key": public_key}, blocking=True
        )
    pw.remove_authorized_client.assert_not_called()


@pytest.mark.parametrize(
    ("side_effect", "return_value", "error_type", "translation_key"),
    [
        (ValueError("not a key"), None, ServiceValidationError, "authorized_client_invalid"),
        (None, False, HomeAssistantError, "authorized_client_remove_failed"),
        (OSError("offline"), None, HomeAssistantError, "authorized_client_remove_failed"),
    ],
)
async def test_remove_authorized_client_failure_is_reported(
    hass, side_effect, return_value, error_type, translation_key
):
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)
    pw.remove_authorized_client.side_effect = side_effect
    pw.remove_authorized_client.return_value = return_value
    with pytest.raises(error_type) as error:
        await hass.services.async_call(
            DOMAIN, "remove_authorized_client", {"public_key": "9f8e7d6c"}, blocking=True
        )
    assert error.value.translation_key == translation_key
    if translation_key == "authorized_client_remove_failed":
        assert not isinstance(error.value, ServiceValidationError)


async def test_v1r_grid_charging_switch_writes_through(hass: HomeAssistant) -> None:
    """pypowerwall writes grid charging over the v1r LAN transport, so v1r gets the switch."""
    pw = make_fake_pw(grid_charging=False)
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    entity_id = _entity_id(hass, "switch", "grid_charging")
    assert hass.states.get(entity_id).state == "off"

    pw.get_grid_charging.return_value = True
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()

    pw.set_grid_charging.assert_called_once_with(True)
    assert hass.states.get(entity_id).state == "on"


async def test_v1r_grid_export_select_writes_through(hass: HomeAssistant) -> None:
    pw = make_fake_pw(grid_export="battery_ok")
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    entity_id = _entity_id(hass, "select", "grid_export")
    assert hass.states.get(entity_id).state == "battery_ok"

    pw.get_grid_export.return_value = "never"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "never"}, blocking=True
    )
    await hass.async_block_till_done()

    pw.set_grid_export.assert_called_once_with("never")
    assert hass.states.get(entity_id).state == "never"


async def test_v1r_entry_has_grid_islanding_buttons(hass: HomeAssistant) -> None:
    """TEDAPI v1r mode is the only mode where go_off_grid/reconnect_grid actually
    work (via pypowerwall's signed v1r send_island_mode() transport), so it's the
    only mode where these buttons are created (see GRID_ISLANDING_CONN_TYPES).
    """
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    registry = er.async_get(hass)
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_reconnect_grid") is not None
    assert registry.async_get_entity_id("button", DOMAIN, f"{DIN}_go_off_grid") is not None


async def test_reconnect_grid_button_calls_pw(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    entity_id = _entity_id(hass, "button", "reconnect_grid")
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()

    pw.reconnect_grid.assert_called_once_with()


async def test_go_off_grid_button_disabled_by_default(hass: HomeAssistant) -> None:
    pw = make_fake_pw()
    await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("button", DOMAIN, f"{DIN}_go_off_grid")
    assert entity_id is not None
    entity_entry = registry.async_get(entity_id)
    assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    # Disabled entities aren't instantiated by the platform, so they have no state.
    assert hass.states.get(entity_id) is None


async def test_go_off_grid_button_calls_pw_with_confirm_when_enabled(
    hass: HomeAssistant,
) -> None:
    pw = make_fake_pw()
    entry = await _setup_entry(hass, pw, V1R_ENTRY_DATA)

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("button", DOMAIN, f"{DIN}_go_off_grid")
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.async_block_till_done()

    with patch(CONNECT_TARGET, return_value=pw):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()

    pw.go_off_grid.assert_called_once_with(True)
