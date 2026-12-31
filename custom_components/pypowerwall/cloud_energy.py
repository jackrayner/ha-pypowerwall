"""Lifetime energy counters from Tesla's Cloud/FleetAPI energy history."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import pypowerwall


class CloudEnergyError(Exception):
    """Tesla's lifetime energy history could not be read or summed."""


# Each PowerwallData lifetime counter, as Tesla's energy history reports it: either the
# sum of per-source component fields, or a single total field, tried in order. Component
# fields are preferred over a total alias, and the two are never added together.
_COMPONENTS: dict[str, tuple[str, ...]] = {
    "grid_energy_exported": (
        "grid_energy_exported_from_solar",
        "grid_energy_exported_from_battery",
        "grid_energy_exported_from_generator",
    ),
    "battery_energy_imported": (
        "battery_energy_imported_from_grid",
        "battery_energy_imported_from_solar",
        "battery_energy_imported_from_generator",
    ),
    "home_energy_imported": (
        "consumer_energy_imported_from_grid",
        "consumer_energy_imported_from_solar",
        "consumer_energy_imported_from_battery",
        "consumer_energy_imported_from_generator",
    ),
}
_TOTALS: dict[str, tuple[str, ...]] = {
    "grid_energy_imported": ("grid_energy_imported",),
    "grid_energy_exported": ("total_grid_energy_exported",),
    "solar_energy_exported": ("solar_energy_exported", "total_solar_generation"),
    "battery_energy_imported": ("total_battery_charge",),
    "battery_energy_exported": ("battery_energy_exported", "total_battery_discharge"),
    "home_energy_imported": ("total_home_usage",),
}
CLOUD_ENERGY_FIELDS = tuple(_TOTALS)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _bucket_value(row: Mapping[str, Any], field: str) -> tuple[float | None, bool]:
    """One bucket's Wh for a counter, and whether a field it carried was unusable."""
    invalid = False
    components = [key for key in _COMPONENTS.get(field, ()) if key in row]
    if components:
        values = [_number(row[key]) for key in components]
        if all(value is not None for value in values):
            return sum(values), False
        invalid = True
    for key in _TOTALS[field]:
        if key in row:
            if (value := _number(row[key])) is not None:
                return value, False
            invalid = True
    return None, invalid


def summarize_lifetime_energy(history: Any) -> dict[str, float]:
    """Sum a ``kind=energy, duration=lifetime`` history into lifetime counters, in kWh.

    Tesla returns buckets rather than a running total. A counter is left out when any
    bucket carries it with an unusable value, since a short total would read as a meter
    reset to Home Assistant. A reply with no usable counter, or only zeros, is rejected.
    """
    if not isinstance(history, Mapping):
        raise CloudEnergyError("energy history is not an object")
    series = history.get("time_series")
    if not isinstance(series, list) or not series:
        raise CloudEnergyError("energy history has no time series")
    totals: dict[str, float] = {}
    invalid: set[str] = set()
    for row in series:
        if not isinstance(row, Mapping):
            raise CloudEnergyError("energy history has a malformed bucket")
        for field in CLOUD_ENERGY_FIELDS:
            value, bad = _bucket_value(row, field)
            if value is not None:
                totals[field] = totals.get(field, 0.0) + value
            elif bad:
                invalid.add(field)
    for field in invalid:
        totals.pop(field, None)
    if not totals:
        raise CloudEnergyError("energy history has no usable counters")
    if not any(value > 0 for value in totals.values()):
        raise CloudEnergyError("energy history contains only zeros")
    return {field: round(value / 1000, 3) for field, value in totals.items()}


def fetch_lifetime_energy(pw: pypowerwall.Powerwall, timeout: float) -> dict[str, float]:
    """Read and sum the site's lifetime energy history. Blocking: run in the executor.

    get_calendar_history() isn't on the Powerwall facade: it's on the Cloud backend
    client, and on the FleetAPI backend's ``fleet`` client.
    """
    client = getattr(pw, "client", None)
    history = getattr(client, "get_calendar_history", None)
    if not callable(history):
        history = getattr(getattr(client, "fleet", None), "get_calendar_history", None)
    if not callable(history):
        raise CloudEnergyError("this connection has no get_calendar_history()")
    try:
        response = history(kind="energy", duration="lifetime", timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - pypowerwall/requests raise many types
        raise CloudEnergyError(f"energy history request failed: {exc!r}") from exc
    if response is None:
        raise CloudEnergyError("energy history request returned nothing")
    return summarize_lifetime_energy(response)
