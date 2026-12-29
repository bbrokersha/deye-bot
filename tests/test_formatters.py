"""Tests for message texts."""

from __future__ import annotations

from datetime import timedelta

from deye_bot import formatters as f
from deye_bot.deye_client import DeyeUnavailableError
from tests.conftest import KYIV, NOW, make_snapshot

OPTS = f.DisplayOptions(capacity_kwh=5.12, tz=KYIV)


def test_format_helpers() -> None:
    assert f.format_power(420) == "420 Вт"
    assert f.format_power(1250) == "1,25 кВт"
    assert f.format_power(None) == "н/д"
    assert f.format_duration(9.5) == "9 год 30 хв"
    assert f.format_duration(0.25) == "15 хв"
    assert f.format_duration(100) == "понад 2 доби"
    assert f.battery_bar(76) == "▰▰▰▰▰▰▰▰▱▱"


def test_render_battery_discharging() -> None:
    text = f.render_battery(make_snapshot(discharge_power=512.0, charge_power=0.0), OPTS, NOW)
    assert "<b>50%</b>" in text
    assert "розряджається, <b>512 Вт</b>" in text
    assert "~2 год 42 хв" in text  # 30% above the reserve of 5,12 kWh, 90% of it, at 512 W
    assert "13:57 (3 хв тому)" in text  # 11:57 UTC, Kyiv is UTC+2 in December
    assert "застаріли" not in text


def test_render_battery_flags_stale_data() -> None:
    text = f.render_battery(make_snapshot(updated_at=NOW - timedelta(minutes=40)), OPTS, NOW)
    assert "40 хв тому" in text
    assert "застаріли" in text


def test_render_grid() -> None:
    on = f.render_grid(make_snapshot({"Grid Frequency": ("50", "Hz")}, purchase_power=1200.0), OPTS, NOW)
    assert "✅ є" in on and "1,25" not in on and "1,20 кВт" in on and "Частота мережі: 50,00 Гц" in on
    unknown = f.render_grid(make_snapshot(purchase_power=0.0), OPTS, NOW)
    assert "❔ невідомо" in unknown and "не вдалося" in unknown


def test_render_load_and_all() -> None:
    snap = make_snapshot(
        {"Total UPS Load Power": ("300", "W")},
        consumption_power=520.0, purchase_power=0.0, discharge_power=410.0, charge_power=0.0,
    )
    load = f.render_load(snap, OPTS, NOW)
    assert "<b>520 Вт</b>" in load and "UPS/backup-вихід: 300 Вт" in load and "батарея: 410 Вт" in load

    summary = f.render_all(snap, OPTS, NOW)
    assert "🔻 розряд 410 Вт" in summary and "(UPS 300 Вт)" in summary
    assert set(f.VIEWS) == {"battery", "grid", "load", "all", "forecast"}


def test_notifications() -> None:
    snap = make_snapshot(discharge_power=512.0)
    off_at = NOW - timedelta(hours=2, minutes=15)
    assert "Світло зникло" in f.notify_grid_off(snap, OPTS, NOW)
    assert "Не було: 2 год 15 хв" in f.notify_grid_on(snap, OPTS, NOW, off_at)
    assert "нижче 30%" in f.notify_low_battery(snap, OPTS, 30)
    assert "20 хв" in f.notify_stale(NOW - timedelta(minutes=20), OPTS, NOW)


def test_render_error_is_friendly() -> None:
    assert "недоступний" in f.render_error(DeyeUnavailableError("x"))
