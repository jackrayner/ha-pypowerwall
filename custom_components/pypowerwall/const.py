"""Constants for the pypowerwall integration."""

DOMAIN = "pypowerwall"

CONF_CONN_TYPE = "conn_type"
CONF_GW_PWD = "gw_pwd"
CONF_AUTHPATH = "authpath"
CONF_SITEID = "siteid"
CONF_RSA_KEY_PATH = "rsa_key_path"
CONF_WIFI_HOST = "wifi_host"

# Connection types, each mapping to a distinct pypowerwall.Powerwall() call shape.
# See coordinator.build_powerwall_kwargs() for exactly which kwargs each one sends.
CONN_TYPE_LOCAL = "local"
CONN_TYPE_TEDAPI = "tedapi"
CONN_TYPE_HYBRID = "hybrid"
CONN_TYPE_TEDAPI_V1R = "tedapi_v1r"
CONN_TYPE_CLOUD = "cloud"
CONN_TYPE_FLEETAPI = "fleetapi"

# Cloud and FleetAPI modes authenticate via a pre-existing token/config cache file
# (produced by `python -m pypowerwall setup` / `python -m pypowerwall.fleetapi setup`
# respectively) rather than credentials a form can collect directly; v1r LAN mode
# similarly needs a pre-registered RSA key file. These three all take a filesystem
# path rather than inline credentials.
FILE_BASED_CONN_TYPES = (CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI, CONN_TYPE_TEDAPI_V1R)

# The file pypowerwall reads from `authpath` in each mode. pypowerwall also writes
# refreshed tokens back into that directory, so it must be writable too.
AUTH_CACHE_FILENAMES = {
    CONN_TYPE_CLOUD: ".pypowerwall.auth",
    CONN_TYPE_FLEETAPI: ".pypowerwall.fleetapi",
}

# set_grid_charging()/set_grid_export() are implemented by the Cloud and FleetAPI
# backends and, since pypowerwall 0.15.0, by the TEDAPI backend as a LAN config write
# over the signed v1r transport. Plain TEDAPI/hybrid/local can't write them -- the
# TEDAPI setters log "requires v1r transport" and return None. Used to gate the
# switch.py and select.py entities that expose them.
GRID_CONTROL_CONN_TYPES = (CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI, CONN_TYPE_TEDAPI_V1R)

# get_grid_charging()/get_grid_export() also work over plain (Gateway Wi-Fi) TEDAPI,
# which reads them from the gateway's config; local and hybrid return None. Gates the
# coordinator's polling. Plain TEDAPI entries get read-only entities for them
# (binary_sensor.py/sensor.py) instead of the switch/select.
GRID_SETTINGS_CONN_TYPES = (*GRID_CONTROL_CONN_TYPES, CONN_TYPE_TEDAPI)
GRID_SETTINGS_READ_ONLY_CONN_TYPES = (CONN_TYPE_TEDAPI,)

# The exact set pypowerwall's set_grid_export() validates against.
GRID_EXPORT_MODES = ["battery_ok", "pv_only", "never"]

# Modes that talk to Tesla's rate-limited cloud API rather than a LAN gateway.
CLOUD_CONN_TYPES = (CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI)

# get_tariff() is likewise Cloud/FleetAPI only (TEDAPI returns an empty mock, local None).
TARIFF_CONN_TYPES = (CONN_TYPE_CLOUD, CONN_TYPE_FLEETAPI)

# go_off_grid()/reconnect_grid() are facade methods on pypowerwall.Powerwall that, as of
# 0.17.3, are only actually implemented by the TEDAPI backend's signed v1r transport
# (send_island_mode()) -- local/TEDAPI (non-v1r)/hybrid/cloud/FleetAPI backends still
# no-op. Used to gate the go_off_grid/reconnect_grid buttons in button.py.
GRID_ISLANDING_CONN_TYPES = (CONN_TYPE_TEDAPI_V1R,)

# network_status() (pypowerwall 0.26.0+) asks the gateway for its Wi-Fi, Ethernet and
# cellular status over TEDAPI; other modes log an error and return None. Used to gate
# the coordinator's polling and the network entities.
NETWORK_STATUS_CONN_TYPES = (CONN_TYPE_TEDAPI, CONN_TYPE_HYBRID, CONN_TYPE_TEDAPI_V1R)
# Each request takes about a second on a Powerwall 3 over v1r, and the status changes
# slowly, so it is read at most this often (seconds) rather than on every poll.
NETWORK_STATUS_INTERVAL = 60
# Before the first answer, stop asking after this many empty results in a row: a
# Powerwall 2 refuses the request over v1r, and pypowerwall logs an error each time.
NETWORK_STATUS_MAX_MISSES = 3
# Interfaces in network_status()'s payload: Wi-Fi, Ethernet and cellular.
NETWORK_INTERFACES = ("wifi", "eth", "gsm")

DEFAULT_SCAN_INTERVAL = 5
# Cloud/FleetAPI modes poll Tesla's rate-limited cloud API rather than a LAN
# gateway, so they default to a slower interval to avoid throttling; see
# CLOUD_CONN_TYPES for which connection types this applies to.
DEFAULT_SCAN_INTERVAL_CLOUD = 60
MIN_SCAN_INTERVAL = 2

MANUFACTURER = "Tesla"

# pypowerwall.Powerwall()'s own default (5s) is tight for TEDAPI mode against a
# Powerwall 3 gateway: building the /api/meters/aggregates response there fans out
# into an extra internal get_pw3_vitals() request, so a single slow gateway/Wi-Fi
# response can blow the budget and surface as a spurious read-timeout UpdateFailed.
# Passed to every connection type in coordinator.build_powerwall_kwargs().
POWERWALL_REQUEST_TIMEOUT = 10

# Cloud/FleetAPI meter aggregates carry no lifetime energy counters (pypowerwall fills
# them with 0), so those modes read them from Tesla's lifetime energy history instead:
# a large, slow request against a rate-limited API, so it gets its own timeout
# (seconds) and is refreshed at most this often, sooner after a failure.
CLOUD_ENERGY_REFRESH_INTERVAL = 3600
CLOUD_ENERGY_RETRY_INTERVAL = 300
CLOUD_ENERGY_TIMEOUT = 15

# A Cloud client only reads .pypowerwall.auth when it connects, so after a failed poll
# the coordinator rebuilds it from the file, at most this often (seconds), to pick up
# tokens rotated by another client on the same file or a re-run of pypowerwall setup.
CLOUD_RECONNECT_INTERVAL = 300

# Max backup (storm watch) actions -- momentary, not persistent state, so they're
# exposed as services (registered in __init__.py, v1r LAN mode only) rather than
# entities. See pypowerwall.Powerwall.schedule_max_backup()/cancel_max_backup().
SERVICE_SCHEDULE_MAX_BACKUP = "schedule_max_backup"
SERVICE_CANCEL_MAX_BACKUP = "cancel_max_backup"
SERVICE_DISPATCH_BATTERY_POWER = "dispatch_battery_power"
SERVICE_RESUME_BATTERY_OPERATION = "resume_battery_operation"
ATTR_DURATION_SECONDS = "duration_seconds"
ATTR_POWER_WATTS = "power_watts"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
SERVICE_LIST_AUTHORIZED_CLIENTS = "list_authorized_clients"
SERVICE_REMOVE_AUTHORIZED_CLIENT = "remove_authorized_client"
ATTR_DETAILS = "details"
ATTR_PUBLIC_KEY = "public_key"
# Comfortably above the largest Powerwall system (~50 kW across stacked units);
# catches unit mistakes like a kW value multiplied by 1000 twice.
MAX_DISPATCH_POWER_WATTS = 50_000
