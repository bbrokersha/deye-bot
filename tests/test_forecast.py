"""Tests for the battery forecast and the high-load warning."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from deye_bot import forecast as fcast
from deye_bot import formatters as f
from deye_bot.forecast import LoadSample
from deye_bot.outage_schedule import DaySchedule, Schedule
from tests.conftest import KYIV, NOW, make_settings, make_snapshot
from tests.test_monitor import GRID_OFF, GRID_ON, Harness

TODAY = date(2026, 12, 7)  # NOW is 14:00 in Kyiv
OPTS = f.DisplayOptions(capacity_kwh=5.12, tz=KYIV, outage_group="3.1")


def schedule(*days: tuple[date, tuple[tuple[int, int], ...]]) -> Schedule:
    return Schedule(
        group="3.1",
        days={d: DaySchedule(slots, None, "loe") for d, slots in days},
        attempted_at=NOW,
        checked_at=NOW,
        checked_via="loe",
    )


AFTERNOON = schedule((TODAY, ((13 * 60, 18 * 60),)))  # 13:00-18:00, 4 hours left


def make(snapshot, sched=AFTERNOON, samples=(), now=NOW):
    return f.forecast_for(snapshot, OPTS, now, sched, samples)


def off(load: float, soc: float = 100, **kwargs):
    return make_snapshot(GRID_OFF, consumption_power=load, battery_soc=soc, **kwargs)


def test_battery_lasts_until_power_returns() -> None:
    fc = make(off(500))  # (100 - 20)% of 5.12 kWh * 0.9 = 3686 Wh
    assert fc.hours == pytest.approx(3686.4 / 500)
    assert fc.needed_hours == pytest.approx(4)
    assert fc.enough is True and fc.max_load_w is None
    text = f.render_forecast(off(500), OPTS, NOW, AFTERNOON)
    assert "✅ <b>Вистачить</b>" in text and "увімкнуть 18:00" in text


def test_battery_does_not_last_and_says_how_much_to_cut() -> None:
    fc = make(off(1500))
    assert fc.enough is False and fc.max_load_w == 920  # 3686 Wh / 4 h, rounded down
    text = f.render_forecast(off(1500), OPTS, NOW, AFTERNOON)
    assert "❌ <b>Не вистачить</b>" in text and "920 Вт" in text


def test_load_is_averaged_over_20_minutes_without_double_counting() -> None:
    at = NOW - timedelta(minutes=3)
    old = LoadSample(at - timedelta(minutes=25), 9000)
    recent = LoadSample(at - timedelta(minutes=9), 200)
    same = LoadSample(at, 5000)  # replaced by the snapshot with the same data time
    snap = make_snapshot(
        {**GRID_OFF, "UPSLoadPower": ("400", "W")}, consumption_power=400.0, battery_soc=100
    )
    fc = make(snap, samples=[old, recent, same])
    assert fc.load_w == 300 and fc.samples == 2


def test_near_zero_load_is_reported_without_division() -> None:
    fc = make(off(0))
    assert fc.problem == "idle_load" and fc.hours is None and fc.enough is None
    assert "неможливо" in f.render_forecast(off(0), OPTS, NOW, AFTERNOON)


def test_missing_data() -> None:
    assert make(make_snapshot(GRID_OFF)).problem == "no_load"
    assert make(make_snapshot(GRID_OFF, battery_soc=None)).problem == "no_soc"


def test_soc_below_the_reserve() -> None:
    fc = make(off(500, soc=12))
    assert fc.hours == 0 and fc.enough is False and fc.max_load_w is None
    assert "на резерві" in f.render_forecast(off(500, soc=12), OPTS, NOW, AFTERNOON)


def test_outage_crossing_midnight() -> None:
    sched = schedule((TODAY, ((22 * 60, 24 * 60),)), (TODAY + timedelta(days=1), ((0, 90),)))
    night = datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc)  # 23:00 in Kyiv
    fc = make(off(500, updated_at=night, fetched_at=night), sched, now=night)
    assert fc.needed_hours == pytest.approx(2.5)  # until 01:30
    text = f.forecast_line(fc, OPTS, night)
    assert "завтра о 01:30" in text and "✅" in text


def test_power_on_checks_the_next_outage() -> None:
    sched = schedule((TODAY, ((16 * 60, 20 * 60),)))
    fc = make(make_snapshot(GRID_ON, consumption_power=1000.0, battery_soc=100), sched)
    assert fc.needed_hours == pytest.approx(4) and fc.enough is False
    assert "На відключення о 16:00" in f.forecast_line(fc, OPTS, NOW)


def test_power_returned_early_looks_at_the_following_outage() -> None:
    sched = schedule((TODAY, ((13 * 60, 15 * 60), (19 * 60, 21 * 60))))
    fc = make(make_snapshot(GRID_ON, consumption_power=500.0), sched)
    assert fc.needed_hours == pytest.approx(2)
    assert fc.outage.start == datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc)


def test_unplanned_outage_invents_no_return_time() -> None:
    sched = schedule((TODAY, ((20 * 60, 22 * 60),)))
    fc = make(off(500), sched)
    assert fc.outage is None and fc.note == "off_schedule" and fc.hours
    text = f.render_forecast(off(500), OPTS, NOW, sched)
    assert "невідомо" in text and "увімкнуть" not in text


def test_stale_data_gives_no_forecast() -> None:
    snap = off(500, updated_at=NOW - timedelta(minutes=16))
    assert make(snap).problem == "stale"
    assert "прогноз не роблю" in f.render_forecast(snap, OPTS, NOW, AFTERNOON)


def test_high_load_rule() -> None:
    check = fcast.check_high_load
    later = NOW + timedelta(minutes=21)
    assert check(2500, 2000, True, None, NOW) == (True, False)
    assert check(2500, 2000, False, NOW, later) == (False, False)  # never dropped
    assert check(900, 2000, False, NOW, NOW) == (False, True)
    assert check(2500, 2000, True, NOW, NOW + timedelta(minutes=5)) == (False, True)  # too soon
    assert check(2500, 2000, True, NOW, later) == (True, False)


# ------------------------------------------------------------------ monitor


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    harness = Harness(make_settings(tmp_path, outage_group="3.1"), tmp_path / "state.json")
    harness.storage.state.schedule = AFTERNOON
    return harness


async def step(h: Harness, minute: int, grid: dict, load: float, soc: float = 100) -> list[str]:
    h.now = NOW + timedelta(minutes=minute)
    return await h.check(
        make_snapshot(grid, consumption_power=load, battery_soc=soc, updated_at=h.now, fetched_at=h.now)
    )


async def test_high_load_alert_is_not_repeated(h: Harness) -> None:
    assert await step(h, 0, GRID_ON, 3000) == []  # power is on: no warning
    first = await step(h, 3, GRID_OFF, 2400)
    assert any("Велике навантаження" in m for m in first)
    assert not any("Велике" in m for m in await step(h, 27, GRID_OFF, 2400))  # never dropped
    await step(h, 30, GRID_OFF, 300)
    assert any("Велике" in m for m in await step(h, 33, GRID_OFF, 2400))


async def test_forecast_turning_bad_is_reported_once(h: Harness, tmp_path: Path) -> None:
    await step(h, 0, GRID_ON, 500)
    off_message = await step(h, 3, GRID_OFF, 500)
    assert len(off_message) == 1 and "Чи вистачить до світла: <b>✅" in off_message[0]
    bad = await step(h, 30, GRID_OFF, 1500)
    assert len(bad) == 1 and "перестало вистачати" in bad[0]
    h.restart(make_settings(tmp_path, outage_group="3.1"))
    assert await step(h, 33, GRID_OFF, 1500) == []
