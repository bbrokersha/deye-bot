"""Interpretation of a Snapshot: battery flow, runtime, grid presence, UPS load.

Pure functions, no I/O: used by both the message formatters and the monitor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from deye_bot.deye_client import DataPoint, Snapshot

# Below this the battery is treated as idle (sensor noise, inverter self-consumption).
IDLE_POWER_W = 20.0
# Importing more than this from the grid proves the grid is present.
GRID_IMPORT_PROOF_W = 50.0
# A grid frequency / voltage above these values means the grid is present.
GRID_MIN_FREQUENCY_HZ = 40.0
GRID_MIN_VOLTAGE_V = 150.0


# --------------------------------------------------------------------------- #
# Battery
# --------------------------------------------------------------------------- #

BatteryState = Literal["charging", "discharging", "idle", "unknown"]


@dataclass(frozen=True)
class BatteryFlow:
    state: BatteryState
    power_w: float = 0.0


def battery_flow(snapshot: Snapshot) -> BatteryFlow:
    """Work out whether the battery is charging or discharging and how fast.

    `chargePower` / `dischargePower` are unambiguous, so they are preferred.
    If they are missing, fall back to `batteryPower`, assuming the Deye
    inverter convention "positive = discharging".
    """
    charge = snapshot.charge_power or 0.0
    discharge = snapshot.discharge_power or 0.0
    if charge > IDLE_POWER_W and charge >= discharge:
        return BatteryFlow("charging", charge)
    if discharge > IDLE_POWER_W:
        return BatteryFlow("discharging", discharge)

    power = snapshot.battery_power
    if power is None:
        if snapshot.charge_power is None and snapshot.discharge_power is None:
            return BatteryFlow("unknown")
        return BatteryFlow("idle")
    if power > IDLE_POWER_W:
        return BatteryFlow("discharging", power)
    if power < -IDLE_POWER_W:
        return BatteryFlow("charging", -power)
    return BatteryFlow("idle")


def stored_energy_kwh(soc: float, capacity_kwh: float) -> float:
    return capacity_kwh * max(0.0, min(soc, 100.0)) / 100


def usable_energy_kwh(soc: float, capacity_kwh: float, min_soc: float = 0.0, efficiency: float = 1.0) -> float:
    """Energy above the shutdown level, after inverter losses."""
    return max(0.0, stored_energy_kwh(soc, capacity_kwh) - capacity_kwh * min_soc / 100) * efficiency


def hours_until_empty(soc: float, capacity_kwh: float, discharge_w: float) -> float | None:
    if discharge_w <= 0:
        return None
    return stored_energy_kwh(soc, capacity_kwh) * 1000 / discharge_w


def hours_until_full(soc: float, capacity_kwh: float, charge_w: float) -> float | None:
    if charge_w <= 0:
        return None
    missing_kwh = capacity_kwh - stored_energy_kwh(soc, capacity_kwh)
    return missing_kwh * 1000 / charge_w


# --------------------------------------------------------------------------- #
# Inverter measure points
# --------------------------------------------------------------------------- #


def point_watts(point: DataPoint) -> float | None:
    """Power of a measure point in W, converting kW. None if it is not a power value."""
    value = point.number
    if value is None:
        return None
    unit = (point.unit or "").strip().lower()
    if unit == "w":
        return value
    if unit == "kw":
        return value * 1000
    return None


def _find_point(
    points: dict[str, DataPoint],
    exact_key: str | None,
    must_contain: tuple[str, ...],
    units: tuple[str, ...],
) -> DataPoint | None:
    if exact_key:
        return points.get(exact_key)
    matches = [
        p
        for key, p in points.items()
        if all(word in key.lower() for word in must_contain)
        and (p.unit or "").strip().lower() in units
    ]
    # Prefer a "total" value over per-phase ones (L1/L2/L3).
    matches.sort(key=lambda p: "total" not in p.key.lower())
    return matches[0] if matches else None


def grid_import_watts(snapshot: Snapshot) -> float | None:
    """Power drawn from the grid, W.

    `purchasePower` is null on some stations; then the net grid power
    `wirePower` is used (positive = import, matches the inverter's TotalGridPower).
    """
    if snapshot.purchase_power is not None:
        return snapshot.purchase_power
    if snapshot.wire_power is not None:
        return max(snapshot.wire_power, 0.0)
    return None


GridState = Literal["on", "off", "unknown"]


@dataclass(frozen=True)
class GridStatus:
    state: GridState
    # The measure point the decision was based on (e.g. grid frequency), if any.
    point: DataPoint | None = None


def grid_status(snapshot: Snapshot, signal_key: str | None = None) -> GridStatus:
    """Is the utility grid present?

    1. A grid frequency (Hz) or voltage (V) measure point from the inverter:
       the configured `signal_key`, or auto-detected by name.
    2. Otherwise: importing power from the grid proves it is present.
    3. Otherwise unknown (zero import alone does not mean an outage).
    """
    points = snapshot.device_points
    if signal_key:
        point = points.get(signal_key)
    else:
        point = _find_point(points, None, ("grid", "freq"), ("hz",)) or _find_point(
            points, None, ("grid", "volt"), ("v",)
        )

    if point is not None and point.number is not None:
        unit = (point.unit or "").strip().lower()
        limit = GRID_MIN_FREQUENCY_HZ if unit == "hz" else GRID_MIN_VOLTAGE_V
        return GridStatus("on" if point.number > limit else "off", point)

    if (grid_import_watts(snapshot) or 0.0) > GRID_IMPORT_PROOF_W:
        return GridStatus("on")
    return GridStatus("unknown")


def ups_load_watts(snapshot: Snapshot, key: str | None = None) -> float | None:
    """Power on the UPS / backup output of the inverter, if the inverter reports it."""
    point = _find_point(snapshot.device_points, key, ("ups",), ("w", "kw"))
    return point_watts(point) if point else None
