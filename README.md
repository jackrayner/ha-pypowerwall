# ha-pypowerwall

<img src="custom_components/pypowerwall/brand/icon.png" alt="pypowerwall icon" width="120" align="right" />

[![GitHub release](https://img.shields.io/github/v/release/jackrayner/ha-pypowerwall)](https://github.com/jackrayner/ha-pypowerwall/releases)
[![HACS](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://hacs.xyz/)
[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jackrayner&repository=ha-pypowerwall&category=integration)

A [HACS](https://hacs.xyz/) custom integration for Home Assistant that connects to a Tesla Powerwall gateway using [pypowerwall](https://github.com/jasonacox/pypowerwall). Home Assistant polls the gateway (or Tesla's cloud) directly and exposes battery, grid, solar, and home power as native entities. Supports every connection mode pypowerwall offers: local TEDAPI, customer login, hybrid, cloud, FleetAPI, and TEDAPI v1r LAN.

## Installation

### Via HACS

1. Click the "Open in HACS" badge above, or in HACS search for "Tesla Powerwall (pypowerwall)".
2. Download it and restart Home Assistant.

### Manual

Copy `custom_components/pypowerwall/` into your Home Assistant `config/custom_components/` directory and restart.

## Setup

Settings → Devices & Services → Add Integration → "Tesla Powerwall (pypowerwall)" → pick a connection type.

Poll interval defaults to 5s (60s for Cloud/FleetAPI, to avoid hammering Tesla's rate-limited cloud API) and is configurable afterward via the integration's Options (2–300 seconds).

### Connection types

| Type | What it needs | Setup |
| --- | --- | --- |
| **TEDAPI** (recommended) | Gateway host + the Wi-Fi password from the gateway's QR sticker | Nothing else — works out of the box on Powerwall 2, Powerwall+, and Powerwall 3. |
| **Hybrid** | The above, plus a Customer Login email/password | Adds supplemental vitals on top of TEDAPI. Requires Customer Login enabled on the gateway. |
| **Local login** | Gateway host + Customer Login email/password | Requires [Customer Login](https://www.tesla.com/support/energy/powerwall/mobile-app/monitoring-from-home-network) enabled on the gateway first (Tesla app or gateway web UI). |
| **Cloud mode** | A directory containing a `.pypowerwall.auth` file | One-time setup *outside* Home Assistant: run `python -m pypowerwall setup` (or `setup -headless` if you can't open a browser on the machine) to log into your Tesla account and create that file, then point the integration at its directory. |
| **FleetAPI** | A directory containing a `.pypowerwall.fleetapi` file | One-time setup outside Home Assistant: register an app at [developer.tesla.com](https://developer.tesla.com), then run `python -m pypowerwall.fleetapi setup` to complete the OAuth flow and create that file. |
| **TEDAPI v1r LAN** | Gateway host + gateway password and/or customer password (at least one) + an RSA private key path | One-time setup outside Home Assistant: run `python -m pypowerwall register` to generate and register an RSA-4096 key pair with the gateway (may require briefly power-cycling it to confirm), then point the integration at the resulting `.pem` (see pypowerwall's [v1r setup guide](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/README.md#v1r-lan-tedapi-setup---option-5-powerwall-3-wired-lan) and [key states](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/README.md#key-states)). The optional WiFi fallback host is described under [v1r WiFi Fallback](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/README.md#v1r-wifi-fallback). Powerwall 3, and Powerwall 2 with a Gateway 2 (reported working by pypowerwall users on firmware 26.26.4; other gateways untested). If only the gateway password is given, its last 5 characters are used as the customer login password. |

Note: Cloud and FleetAPI modes poll Tesla's cloud API rather than the local gateway, even though the integration as a whole is classified `local_polling` in its manifest (Home Assistant only allows one `iot_class` per integration, and 4 of the 6 connection types above are genuinely local).

The three file-based modes (Cloud, FleetAPI, TEDAPI v1r) authenticate via an artifact pypowerwall's own CLI setup tools produce — Tesla's login flow needs a real browser (or a token you paste in headlessly), so there's no way to complete it from a single Home Assistant form. Run the relevant `setup`/`register` command once, on any machine, then tell the integration where the resulting file lives.

For Cloud and FleetAPI, enter the directory **as Home Assistant sees it** (for example `/config/pypowerwall` on Home Assistant OS or a container, not the path on the machine where you ran `setup`). The directory must be writable, because pypowerwall saves refreshed Tesla tokens back into it, and persistent: on Home Assistant OS or a container, keep it under `/config` (or `/share`), since other paths are inside the container and are wiped when Home Assistant updates. Tesla invalidates each refresh token once it's used, so give Home Assistant its own copy of the file rather than sharing one with pypowerwall running elsewhere (each copy's refreshes break the other). Cloud mode is selected by picking "Cloud mode" in the connection menu; no gateway host is needed.

### Cloud mode troubleshooting

- **"No .pypowerwall.auth … file found"**: the path isn't visible to Home Assistant, or the file is missing. Copy `.pypowerwall.auth` into a directory under `/config` and enter that path.
- **"Unable to connect to Powerwall (cloud mode)" with a valid file**: the login in the file has probably expired (a log line such as `Login failure - MissingCodeError` means Tesla rejected it). Re-run `python -m pypowerwall setup` and replace the file. A running Cloud entry picks up the new file within about five minutes of its next failed poll, without a restart.

### Localization

The integration ships a translation file for every language Home Assistant supports and follows your Home Assistant instance's configured language automatically (Settings → System → General → Language) — no per-integration language setting. Coverage of less common languages is machine-translated rather than native-checked; if you spot an awkward or incorrect string in your language, please open an issue or PR.

## Entities

| Entity | Platform | Notes |
| --- | --- | --- |
| Battery level | sensor | `%`, from customer API scale |
| Battery level (Tesla app) | sensor | `%`, app-scaled value |
| Battery reserve | number | `%`, 0-100, writable — sets the backup reserve |
| Battery mode | select | `self_consumption` / `backup` / `autonomous`, writable — sets the operation mode |
| Grid charging | switch | writable — allow/disallow charging the battery from the grid. **Cloud, FleetAPI and TEDAPI v1r LAN modes only** (in v1r it is a config write to the gateway over the LAN, no cloud account needed). |
| Grid export | select | `battery_ok` / `pv_only` / `never`, writable — sets the grid export policy. **Cloud, FleetAPI and TEDAPI v1r LAN modes only.** |
| Grid charging | binary_sensor | read-only — whether charging the battery from the grid is allowed, read from the gateway's config. **TEDAPI (Gateway Wi-Fi) mode only**, which can read the setting but not change it; use v1r to change it from Home Assistant. |
| Grid export | sensor | `battery_ok` / `pv_only` / `never`, read-only — the grid export policy from the gateway's config. **TEDAPI (Gateway Wi-Fi) mode only**, as above. |
| Backup time remaining | sensor | hours |
| Grid power | sensor | W, signed — negative while exporting, positive while importing |
| Grid import power | sensor | W, the importing portion of grid power as a positive value (0 when exporting or idle) |
| Grid export power | sensor | W, the exporting portion of grid power as a positive value (0 when importing or idle) |
| Solar power | sensor | W |
| Battery power | sensor | W, signed — negative while charging, positive while discharging |
| Battery import power | sensor | W, the charging portion of battery power as a positive value (0 when discharging or idle) |
| Battery export power | sensor | W, the discharging portion of battery power as a positive value (0 when charging or idle) |
| Battery available charge power | sensor | W, how much the batteries could charge at right now (the sum over every battery). Added once a poll reports it: Powerwall 2 over TEDAPI does; Powerwall 3 and the Cloud/FleetAPI modes don't report it, so they get no entity. |
| Battery available discharge power | sensor | W, how much the batteries could discharge at right now, same source and same rule. |
| Battery energy charged | sensor | kWh, cumulative, `total_increasing` — the gateway's own lifetime battery-meter counter, not a client-side estimate. Use for the Energy dashboard's "energy going into the battery." |
| Battery energy discharged | sensor | kWh, cumulative, `total_increasing`, same source. Use for the Energy dashboard's "energy coming out of the battery." |
| Grid energy imported | sensor | kWh, cumulative, `total_increasing` — the gateway's own lifetime site-meter counter. Use for the Energy dashboard's "grid consumption." |
| Grid energy exported | sensor | kWh, cumulative, `total_increasing`, same source. Use for the Energy dashboard's "return to grid." |
| Solar energy produced | sensor | kWh, cumulative, `total_increasing` — the gateway's own lifetime solar-meter counter. Use for the Energy dashboard's "solar production." |
| Home energy consumed | sensor | kWh, cumulative, `total_increasing` — the gateway's own lifetime load counter. |
| Battery import energy (estimated) | sensor | kWh, cumulative, `total_increasing`. **⚠️ Disabled by default.** A client-side trapezoidal (Riemann sum) integration of battery import power, updated once per poll. See callout below. |
| Battery export energy (estimated) | sensor | kWh, cumulative, `total_increasing`. **⚠️ Disabled by default.** Same as above, integrating battery export power. |
| Grid import energy (estimated) | sensor | kWh, cumulative, `total_increasing`. **⚠️ Disabled by default.** Same as above, integrating grid import power. |
| Grid export energy (estimated) | sensor | kWh, cumulative, `total_increasing`. **⚠️ Disabled by default.** Same as above, integrating grid export power. |
| Home energy (estimated) | sensor | kWh, cumulative, `total_increasing`. **⚠️ Disabled by default.** Same as above, integrating home power directly (load is always consumption, no import/export split). |
| Home power | sensor | W |
| Grid status | sensor | `UP` / `DOWN` / `SYNCING` |
| Grid connected | binary_sensor | connectivity, derived from grid status |
| Battery calibration | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports the `CalibrationRequested` or `BatteryCalibration` alert (see [`docs/alerts.md`](./docs/alerts.md)). |
| Battery fault | binary_sensor | **⚠️ Disabled by default.** Diagnostic, `problem` class, on while the gateway reports the `BatteryFault` alert (one or more inverter blocks faulted). |
| Manually disconnected from grid | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports `ScheduledIslandContactorOpen`, which separates a deliberate disconnect from a grid outage. |
| Battery at reserve limit | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports `SelfConsumptionReservedLimit` (the battery reached its reserve limit in self-consumption mode and the home switched to the grid). |
| Solar charge only limited | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports `SolarChargeOnlyLimited` (the system is set to charge only from solar and solar isn't available). |
| Backfeed limited | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports `BackfeedLimited` (the system is configured for inadvertent export and won't discharge further to respect that limit). |
| Site minimum power limited | binary_sensor | **⚠️ Disabled by default.** Diagnostic, on while the gateway reports `SiteMinPowerLimited` (a command couldn't be met because the site minimum power limit is set). |
| Active alerts | sensor | count of active alerts; the alert names (e.g. `GridCodesWrite`) are in the `alerts` attribute, sorted, for templates and automations; see [`docs/alerts.md`](./docs/alerts.md) for what the known alerts mean |
| Firmware version | sensor | diagnostic |
| Uptime | sensor | diagnostic, seconds |
| Site import limit, site export limit | sensor | diagnostic, kW, the most power the site may import from or export to the grid, as the installer set it on the gateway (`max_site_meter_power_kW`/`min_site_meter_power_kW` from `/api/site_info`). **Unknown while no limit is set** in that direction, which is the default. When an import limit is set the Powerwall first slows its charging and then discharges to keep the site under it. Read every 30 minutes, and only appear once a read reports them. |
| Nominal system power | sensor | diagnostic, kW, the system's nominal power from `/api/site_info` (`nominal_system_power_kW`): the gateway's configured value in local and TEDAPI modes (it can be below the nameplate, e.g. a derated single-phase install), the nameplate in Cloud and FleetAPI. Read every 30 minutes. |
| Tariff name, utility, code, currency | sensor | diagnostic, the site's utility tariff from `get_tariff()` ([fields](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/API.md#tesla-tariff-and-time-of-use-settings)). **Cloud and FleetAPI modes only.** |
| `<device>` temperature | sensor | one per battery pack reported by `vitals()`, added dynamically |
| `<device>` string A–F power, current, voltage | sensor | Solar string readings in W, A, and V, enabled by default and added dynamically when reported. Supports Powerwall 3 over TEDAPI, including v1r LAN. Uses the same `vitals()` data as pypowerwall's `strings()` API; Powerwall 3 string power is calculated upstream from voltage × current. Each inverter keeps separate sensors. Reported unused inputs may show zero; missing readings become unavailable. |
| `<device>` fan A/B speed, duty | sensor | **⚠️ Disabled by default.** Diagnostic RPM and drive duty-cycle (%) for each Powerwall 3 inverter fan, added dynamically. Needs a TEDAPI-backed mode with the default `V2024_06` API version ([why](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/RELEASE.md)); not reported by Powerwall 2, Cloud, or FleetAPI. |
| Reconnect to grid | button | physically closes the grid contactor, reconnecting the home to the utility grid |
| Disconnect from grid | button | **⚠️ Disabled by default.** See callout below before enabling. |

### Estimated energy sensors

The five "(estimated)" energy sensors above are a **fallback** for the gateway-counter energy sensors (battery, grid, home): on some hardware, the gateway's own lifetime meter counters (`energy_imported`/`energy_exported` in `/api/meters/aggregates`) don't populate reliably, so these sensors client-side integrate the corresponding power sensor (trapezoidal/Riemann-sum: average of two consecutive power readings × elapsed time between them) as an approximation instead. They're a strictly less accurate substitute — missed samples between polls and no sub-interval resolution, versus the gateway's own hardware meter — so they ship **disabled by default**; enable the ones you need via Settings → Devices & Services → Entities → find it → enable, only if the real-meter sensors aren't working for you. Their running totals persist across Home Assistant restarts (`RestoreEntity`), same as any other `total_increasing` energy sensor.

### Energy dashboard

To add the battery to Home Assistant's Energy dashboard, go to Settings → Dashboards → Energy → Battery → Add battery, and pick "Battery energy charged" for "Energy going into the battery" and "Battery energy discharged" for "Energy coming out of the battery". For the grid, use "Grid energy imported" and "Grid energy exported"; for solar production, "Solar energy produced". All of these are the gateway's own lifetime counters, so they keep counting while Home Assistant is down, unlike a Riemann-sum integration of the power sensors.

In **Cloud and FleetAPI modes** these six lifetime sensors come from Tesla's lifetime energy history instead, since those modes have no gateway meter counters. The integration fetches it when it starts and then once an hour (5 minutes after a failed fetch), so the sensors move in hourly steps rather than with every poll. The Energy dashboard handles that fine, but hourly figures can lag by up to an hour. Until the first successful fetch they read unknown. A refresh that comes back lower than the last value is ignored, so a short or partial reply from Tesla can't look like a meter reset.

The gateway's counters and Tesla's history may differ: the local-mode totals don't necessarily match the Tesla app or the Cloud and FleetAPI totals. Switching an existing installation between local and Cloud or FleetAPI modes can therefore make these sensors jump.

**⚠️ "Disconnect from grid" physically opens the Powerwall's grid contactor.** Pressing it islands the home from the utility grid: solar keeps producing and the battery serves home load, but there's a real-world ~30 second solar production dropout while the contactor switches over, and the home stays off-grid until "Reconnect to grid" is pressed (or the gateway is otherwise commanded to reconnect). Because a button press is irreversible-in-the-moment and affects the physical grid connection, this entity ships **disabled** — it will not appear as an active entity until you explicitly enable it via its entity settings (Settings → Devices & Services → Entities → find it → enable). Note that as of pypowerwall 0.16.1 this method isn't yet implemented by any backend (local/TEDAPI/hybrid/cloud/FleetAPI) and currently no-ops with a logged error regardless of connection mode; the entity is included as forward-compatible surface for whenever a backend adds support, and is intentionally not gated by connection type since none is currently known to work.

The following write actions are exposed as [Home Assistant actions/services](https://www.home-assistant.io/docs/scripts/service-calls/) rather than entities, since they're momentary rather than persistent state, and only available in **TEDAPI v1r LAN mode** (see pypowerwall's [backup events docs](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/API.md#backup-events-v1r-mode-only), [battery dispatch docs](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/API.md#timed-battery-dispatch-v1r-mode-only) and [authorized clients docs](https://github.com/jasonacox/pypowerwall/blob/v0.28.5/API.md#authorized-clients)). With one loaded v1r entry they act on it; with several, every action needs `config_entry_id` to pick the gateway, and an entry of another connection type is rejected:

| Service | Fields | Notes |
| --- | --- | --- |
| `pypowerwall.schedule_max_backup` | `duration_seconds` (optional, default `7200`); `config_entry_id` (optional with one loaded v1r entry) | Starts a manual backup event (storm watch / max backup mode) for the given duration. |
| `pypowerwall.cancel_max_backup` | `config_entry_id` (optional with one loaded v1r entry) | Cancels the current manual backup event. |
| `pypowerwall.dispatch_battery_power` | `power_watts`, `duration_seconds` (both required); `config_entry_id` (optional with one loaded v1r entry) | Requests −50000 to 50000 W for 1–86400 whole seconds. Positive watts discharge, negative watts charge, and zero requests idle battery power. A new dispatch replaces the power and timer. |
| `pypowerwall.resume_battery_operation` | `config_entry_id` (optional with one loaded v1r entry) | Releases a dispatch early and resumes the configured operating mode; also succeeds when no dispatch is active. Does not cancel a manual max-backup event. |
| `pypowerwall.list_authorized_clients` | `details` (optional, default `false`); `config_entry_id` (optional with one loaded v1r entry) | Returns the keys paired with the gateway (Tesla app, vehicles, v1r clients such as this integration) as response data: each key's fingerprint, type, roles, state (for example `VERIFIED` or `PENDING_VERIFICATION`), when it was added, and `current_key: true` for the key this integration connects with. `details: true` adds descriptions, identifiers and base64 public keys. Read-only; it must be called with `response_variable` (or from Developer tools → Actions). |
| `pypowerwall.remove_authorized_client` | `public_key` (required); `config_entry_id` (optional with one loaded v1r entry) | Removes one paired key, for example a stale one stuck in `PENDING_VERIFICATION`. Takes a fingerprint prefix of at least 8 characters, or the key as listed or in PEM. Nothing is removed unless it matches exactly one key, and the key this integration connects with is always refused. |

**Battery dispatch: use at your own risk.** This undocumented Tesla command overrides backup reserve and grid export settings while running: discharge can drain below the reserve or export even when export is disabled. Charging can draw from the grid and may ignore the grid-charging setting; outage behavior is untested. These are upstream-documented risks, and the integration does not enforce those limits. The gateway resumes its configured mode at expiry; prefer short durations and renew only as needed. No dispatch is automatically restored after a Home Assistant restart.

Both dispatch actions require a loaded v1r entry and a paired RSA key; firmware support and gateway power and duration limits apply. The gateway may reject values within the integration's allowed range; for example, a Powerwall 3 gateway rejected a duration above 3600 seconds (1 hour). The ±50000 W bound is only a guard against unit mistakes; the gateway enforces its own lower limits. A rejected or unacknowledged command raises an action error. Successful commands refresh the sensors and optionally return the upstream acknowledgement through `response_variable`; that response describes the request, not measured power. Check the battery power sensor to observe the actual result.

Example: request 1000 W discharge for 30 seconds, using the only loaded v1r entry:

```yaml
action: pypowerwall.dispatch_battery_power
data:
  power_watts: 1000
  duration_seconds: 30
response_variable: dispatch_ack
```

To release it before the duration ends:

```yaml
action: pypowerwall.resume_battery_operation
data: {}
```

**Removing a key can't be undone from Home Assistant.** The removed client can no longer send the gateway signed commands; pairing it again needs registration and verification (for a Powerwall 3, toggling its On/Off switch). Removing the Tesla app's or a vehicle's key affects those clients, so check the list first. Key descriptions returned with `details: true` are often a person's or device's name; they are only returned to the caller, never stored in entity state.

Example: list the paired keys, then remove a stale one by fingerprint prefix:

```yaml
action: pypowerwall.list_authorized_clients
data: {}
response_variable: clients
```

```yaml
action: pypowerwall.remove_authorized_client
data:
  public_key: 9f8e7d6c
```

### Automation examples

[`docs/automations.md`](./docs/automations.md) has ready-to-paste automations for common cases: charging from the grid in a cheap time window, stopping export at negative prices, max backup during a weather warning, and a grid outage notification.

## Development

See [`CONTRIBUTING.md`](./CONTRIBUTING.md) for a fuller walkthrough of the dev setup, test architecture, and commit/PR conventions.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

python3 -m pytest
```

`requirements-dev.txt` adds `pytest` and `pytest-homeassistant` (a full Home Assistant core install used only for testing) on top of `requirements.txt`.

### Releases

Versions are cut automatically by [release-please](https://github.com/googleapis/release-please) from [Conventional Commits](https://www.conventionalcommits.org/) on `main` (`feat:` → minor, `fix:` → patch, `feat!:`/`BREAKING CHANGE:` → major). It keeps a running release PR up to date with the changelog and version bump; merging that PR tags the release and updates `manifest.json` automatically. Commits that don't follow the convention don't trigger a release.

## Project structure

```text
custom_components/pypowerwall/
├── manifest.json         # HA integration metadata, pypowerwall dependency
├── const.py
├── config_flow.py        # connection-type menu + one form per mode, and options (scan interval)
├── coordinator.py         # DataUpdateCoordinator polling pypowerwall.Powerwall; builds Powerwall() kwargs per mode
├── entity.py               # shared device_info base entity
├── sensor.py
├── binary_sensor.py
├── number.py               # battery reserve control
├── select.py                # battery mode control, grid export control (Cloud/FleetAPI/v1r only)
├── switch.py                # grid charging control (Cloud/FleetAPI/v1r only)
├── button.py                # go off-grid / reconnect to grid (disconnect button disabled by default)
├── services.yaml            # max-backup and timed battery dispatch actions (v1r LAN mode only)
├── brand/                 # icon.png / icon@2x.png (HA 2026.3+ reads this directly, no brands-repo PR needed)
├── translations/         # en.json + one file per HA-supported language; no strings.json (Core-only build artifact, unused by custom integrations)
hacs.json
tests/
├── conftest.py            # make_fake_pw() stub
├── test_coordinator.py    # pure unit tests: pypowerwall -> PowerwallData mapping, per-mode kwargs building
├── test_config_flow.py    # menu navigation + one success test per connection type
├── test_controls.py       # write-action entities/services driven through real HA service calls
└── test_setup.py          # full entry setup/unload against a stubbed Powerwall client
```

## License

MIT — see [LICENSE](./LICENSE).
