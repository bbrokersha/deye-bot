"""Tests for battery, grid and UPS interpretation."""

from __future__ import annotations

from deye_bot import metrics as m
from tests.conftest import make_snapshot


def test_flow_prefers_charge_and_discharge_fields() -> None:
    assert m.battery_flow(make_snapshot(charge_power=800.0, discharge_power=0.0)) == m.BatteryFlow("charging", 800.0)
    assert m.battery_flow(make_snapshot(charge_power=0.0, discharge_power=300.0)) == m.BatteryFlow(
        "discharging", 300.0
    )
    assert m.battery_flow(make_snapshot(charge_power=5.0, discharge_power=3.0)).state == "idle"


def test_flow_falls_back_to_battery_power() -> None:
    assert m.battery_flow(make_snapshot(battery_power=-600.0)) == m.BatteryFlow("charging", 600.0)
    assert m.battery_flow(make_snapshot(battery_power=250.0)) == m.BatteryFlow("discharging", 250.0)
    assert m.battery_flow(make_snapshot()).state == "unknown"


def test_runtime_estimates() -> None:
    # 50% of 5.12 kWh = 2.56 kWh at 512 W -> 5 h
    assert m.hours_until_empty(50, 5.12, 512) == 5.0
    # missing 2.56 kWh at 1280 W -> 2 h
    assert m.hours_until_full(50, 5.12, 1280) == 2.0
    assert m.hours_until_empty(50, 5.12, 0) is None


def test_grid_from_frequency_point() -> None:
    on = make_snapshot({"Grid Frequency": ("50.01", "Hz")})
    off = make_snapshot({"Grid Frequency": ("0", "Hz")})
    assert m.grid_status(on).state == "on"
    assert m.grid_status(on).point.key == "Grid Frequency"
    assert m.grid_status(off).state == "off"


def test_grid_from_voltage_point_and_configured_key() -> None:
    snap = make_snapshot({"Grid Voltage L1": ("0.0", "V"), "Custom": ("230", "V")})
    assert m.grid_status(snap).state == "off"
    assert m.grid_status(snap, signal_key="Custom").state == "on"


def test_grid_from_import_or_unknown() -> None:
    assert m.grid_status(make_snapshot(purchase_power=800.0)).state == "on"
    # No inverter signal and no import: an outage cannot be told apart.
    assert m.grid_status(make_snapshot(purchase_power=0.0)).state == "unknown"


def test_ups_load_detection_and_units() -> None:
    snap = make_snapshot({
        "UPS Load L1 Power": ("100", "W"),
        "Total UPS Load Power": ("0.35", "kW"),
        "UPS Frequency": ("50", "Hz"),
    })
    assert m.ups_load_watts(snap) == 350.0
    assert m.ups_load_watts(snap, key="UPS Load L1 Power") == 100.0
    assert m.ups_load_watts(make_snapshot()) is None


def test_real_station_shape_with_null_purchase_power() -> None:
    """Shape seen on a real single-phase Deye hybrid (values from a probe run)."""
    snap = make_snapshot(
        {"GridFrequency": ("49.96", "Hz"), "UPSLoadPower": ("945", "W"), "GridRelayStatus": ("Pull-in", None)},
        battery_soc=100.0, battery_power=-25.0, charge_power=None, discharge_power=None,
        consumption_power=945.0, purchase_power=None, wire_power=1006.0, grid_power=None,
    )
    assert m.grid_import_watts(snap) == 1006.0
    assert m.grid_status(snap).state == "on"
    assert m.ups_load_watts(snap) == 945.0
    assert m.battery_flow(snap) == m.BatteryFlow("charging", 25.0)
    # Exporting shows as zero import.
    assert m.grid_import_watts(make_snapshot(wire_power=-300.0)) == 0.0
