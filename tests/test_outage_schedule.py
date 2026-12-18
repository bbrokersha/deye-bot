"""Tests for the outage schedule: parsers on saved responses, sources, notifications."""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from deye_bot import formatters as f
from deye_bot import outage_schedule as o
from deye_bot.config import ConfigError, _parse_outage_group
from deye_bot.monitor import Monitor, ScheduleMonitor
from deye_bot.storage import Storage
from tests.conftest import KYIV, make_settings, make_snapshot
from tests.test_monitor import FakeDeye

FIXTURES = Path(__file__).parent / "fixtures" / "outage"
D16, D17, D18 = date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18)
H = 60


def load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def at(day: date, time: str) -> datetime:
    hours, minutes = map(int, time.split(":"))
    return o.to_utc(day, hours * 60 + minutes, KYIV)


def day(*slots: o.Slot, as_of: str = "10:00", source: str = o.LOE) -> o.DaySchedule:
    return o.DaySchedule(tuple(slots), at(D16, as_of), source)


def schedule(days: o.Days, **kwargs: Any) -> o.Schedule:
    base = dict(group="3.1", days=days, checked_at=at(D16, "12:00"), checked_via=o.LOE)
    return o.Schedule(**(base | kwargs))


# --------------------------------------------------------------------------- parsers


def test_official_responses() -> None:
    assert o.parse_loe(load("loe_today_outages"), "3.1", KYIV) == (
        D16, day((6 * H, 570), (990, 1170), as_of="21:43"))
    assert o.parse_loe(load("loe_tomorrow_outages"), "3.1", KYIV) == (D17, day((840, 1110), as_of="21:11"))
    assert o.parse_loe(load("loe_tomorrow_outages"), "1.2", KYIV)[1].slots[-1] == (21 * H, 24 * H)
    assert o.parse_loe(load("loe_today_no_outage"), "3.1", KYIV)[1].slots == ()
    assert o.parse_loe(load("loe_tomorrow_empty"), "3.1", KYIV) is None


@pytest.mark.parametrize("old, new", [
    ("Група 3.1.", "Черга 3.1."),
    ("Група 3.1. Електроенергії немає", "Група 3.1. Можливі відключення"),
    ("з 06:00 до 09:30, з 16:30", "з 06:00 до 25:30, з 16:30"),
    ("з 06:00 до 09:30, з 16:30", "з 09:30 до 06:00, з 16:30"),
    ("на 16.12.2026", "на 32.12.2026"),
])
def test_changed_official_format_is_rejected(old: str, new: str) -> None:
    item = {"rawHtml": load("loe_today_outages")["rawHtml"].replace(old, new, 1)}
    with pytest.raises(o.ScheduleFormatError):
        o.parse_loe(item, "3.1", KYIV)


@pytest.mark.parametrize("item", [None, [], {}, {"rawHtml": "<p>Технічні роботи</p>"}])
def test_unexpected_official_answer_is_rejected(item: Any) -> None:
    with pytest.raises(o.ScheduleFormatError):
        o.parse_loe(item, "3.1", KYIV)


def test_zero_length_schedule_is_rejected() -> None:
    with pytest.raises(o.ScheduleFormatError, match="zero-length"):
        o.parse_loe(load("loe_broken_zero_length"), "3.1", KYIV)


def test_mirror_agrees_with_official_for_every_group() -> None:
    for group in (f"{a}.{b}" for a in range(1, 7) for b in (1, 2)):
        day_, official = o.parse_loe(load("loe_today_no_outage"), group, KYIV)
        copy_ = o.parse_mirror(load("mirror_today"), group, KYIV)[day_]
        assert (copy_.slots, copy_.as_of, copy_.source) == (official.slots, official.as_of, o.MIRROR)


def test_mirror_half_hours_and_unknown_codes() -> None:
    data = load("mirror_today")
    [hours] = [groups["GPV3.1"] for groups in data["fact"]["data"].values()]
    hours.update({"7": "second", "8": "no", "9": "first"})
    assert o.parse_mirror(data, "3.1", KYIV)[D18].slots == ((390, 510),)

    broken = copy.deepcopy(data)
    next(iter(broken["fact"]["data"].values()))["GPV3.1"]["7"] = "maybe"
    for bad in (broken, {"fact": {}}, None):
        with pytest.raises(o.ScheduleFormatError):
            o.parse_mirror(bad, "3.1", KYIV)


# --------------------------------------------------------------------------- time


def test_dst_and_midnight() -> None:
    assert at(D18, "16:00") == datetime(2026, 12, 18, 14, tzinfo=timezone.utc)
    short = date(2026, 10, 25)
    assert o.to_utc(short, 1440, KYIV) - o.to_utc(short, 0, KYIV) == timedelta(hours=25)
    days = {D16: day((1320, 1440)), D17: day((0, 90))}
    assert o.timeline(days, KYIV) == [o.Outage(at(D16, "22:00"), at(D17, "01:30"))]


# --------------------------------------------------------------------------- sources


@pytest.fixture
async def client():
    c = o.ScheduleClient("3.1", KYIV)
    yield c
    await c.aclose()


def mock(today: httpx.Response, tomorrow: httpx.Response, mirror: httpx.Response | None = None) -> None:
    respx.get(o.LOE_TODAY_URL).mock(return_value=today)
    respx.get(o.LOE_TOMORROW_URL).mock(return_value=tomorrow)
    if mirror is not None:
        respx.get(o.MIRROR_URL).mock(return_value=mirror)


def ok(name: str) -> httpx.Response:
    return httpx.Response(200, json=load(name))


@respx.mock
async def test_official_source_is_first(client) -> None:
    mock(ok("loe_today_outages"), ok("loe_tomorrow_outages"))
    source, days = await client.load(at(D16, "22:00"))
    assert source == o.LOE and list(days) == [D16, D17]


@respx.mock
@pytest.mark.parametrize("bad", [
    httpx.Response(503), httpx.Response(200, text="<html>"), httpx.Response(200, json={"rawHtml": "<p>new</p>"}),
])
async def test_fallback_to_mirror(client, bad: httpx.Response) -> None:
    mock(bad, ok("loe_tomorrow_empty"), ok("mirror_today"))
    source, days = await client.load(at(D18, "18:00"))
    assert source == o.MIRROR and days[D18].slots == ()


@respx.mock
async def test_old_data_is_not_trusted(client) -> None:
    mock(ok("loe_today_outages"), ok("loe_tomorrow_empty"), ok("mirror_today"))
    assert await client.load(at(date(2026, 12, 25), "18:00")) is None


@respx.mock
async def test_today_survives_broken_tomorrow(client) -> None:
    mock(ok("loe_today_outages"), httpx.Response(500))
    source, days = await client.load(at(D16, "22:00"))
    assert source == o.LOE and list(days) == [D16]


def test_mirror_replaces_only_older_days() -> None:
    saved = {D16: day((960, 1080), as_of="15:00")}
    newer = {D16: day(as_of="17:00", source=o.MIRROR)}
    assert o.merge_days(saved, {D16: day(as_of="10:00", source=o.MIRROR)}, D16) == saved
    assert o.merge_days(saved, newer, D16) == newer
    assert o.merge_days(newer, saved, D16) == saved  # the official source always wins
    assert o.merge_days({date(2026, 12, 14): day()} | saved, {}, D16) == saved


# --------------------------------------------------------------------------- bot


class StubClient:
    def __init__(self, days: o.Days | None) -> None:
        self.days = days
        self.calls = 0

    async def load(self, now: datetime) -> tuple[str, o.Days] | None:
        self.calls += 1
        return None if self.days is None else (o.LOE, self.days)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.settings = make_settings(tmp_path, outage_group="3.1")
        self.opts = f.DisplayOptions.from_settings(self.settings)
        self.client = StubClient({})
        self.sent: list[str] = []
        self.now = at(D16, "00:00")
        self.restart()

    def restart(self) -> None:
        self.storage = Storage(self.settings.data_dir / "state.json")

        async def send(text: str) -> None:
            self.sent.append(text)

        self.monitor = ScheduleMonitor(self.client, self.storage, self.settings, send, clock=lambda: self.now)
        self.grid = Monitor(FakeDeye(), self.storage, self.settings, send)

    async def check(self, time: str, days: o.Days | None, on: date = D16) -> list[str]:
        """One step after a restart: everything must survive in state.json."""
        self.restart()
        self.sent.clear()
        self.client.days, self.now = days, at(on, time)
        await self.monitor.check_once()
        return list(self.sent)

    def see_grid(self, is_on: bool, time: str) -> list[str]:
        snapshot = make_snapshot({"GridFrequency": ("50" if is_on else "0", "Hz")}, updated_at=at(D16, time))
        return self.grid.evaluate(snapshot, snapshot, at(D16, time) + timedelta(minutes=2))


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


async def test_reminders_come_once(h: Harness) -> None:
    days = {D16: day((960, 1080))}
    assert await h.check("15:00", days) == []  # first run: nothing to announce
    [off] = await h.check("15:30", days)
    assert "Через 30 хв планове відключення" in off and "З 16:00 до 18:00" in off and "Львівобленерго" in off
    assert await h.check("15:31", days) == []
    [on] = await h.check("17:30", days)
    assert "Через 30 хв планове увімкнення" in on
    assert await h.check("17:31", days) == []


async def test_schedule_changes(h: Harness) -> None:
    await h.check("09:00", {D16: day((360, 480), (960, 1080))})
    # Reissued with the same hours, or only past hours edited: silence.
    assert await h.check("10:00", {D16: day((360, 450), (960, 1080), as_of="09:50")}) == []
    [changed] = await h.check("13:00", {D16: day((960, 1170))})
    assert "Графік на сьогодні змінився" in changed
    assert "Стало: <b>з 16:00 до 19:30</b>" in changed
    [cancelled] = await h.check("14:00", {D16: day()})
    assert "Стало: <b>без відключень</b>" in cancelled


async def test_tomorrow_is_announced_once(h: Harness) -> None:
    evening = {D16: day(), D17: day((840, 1110))}
    await h.check("20:00", {D16: day()})
    [fresh] = await h.check("21:15", evening)
    assert "Графік на завтра, 17.12" in fresh and "З 14:00 до 18:30" in fresh
    assert await h.check("21:30", evening) == []
    assert await h.check("00:05", evening, on=D17) == []


async def test_saved_schedule_when_sources_are_down(h: Harness) -> None:
    await h.check("12:00", {D16: day((960, 1080))})
    await h.check("12:05", {D16: day((960, 1080))})
    assert h.client.calls == 1  # cached for 10 minutes
    await h.check("13:00", None)
    text = f.render_schedule(h.storage.state.schedule, h.opts, h.now)
    assert "з 16:00 до 18:00" in text
    assert "Перевірено: 12:00 (1 год тому)" in text
    assert "останній збережений графік" in text


def test_damaged_schedule_does_not_reset_the_state(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"low_battery_threshold": 25, "schedule": {"group": "3.1"}, "outage_notified": 5}))
    state = Storage(path).state
    assert (state.low_battery_threshold, state.schedule, state.outage_notified) == (25, None, None)


def test_unplanned_outage(h: Harness) -> None:
    h.storage.state.schedule = schedule({D16: day((960, 1080))})
    h.see_grid(True, "11:00")
    [off] = h.see_grid(False, "12:00")
    assert "Світло зникло" in off and "Відключення не за графіком" in off
    assert h.see_grid(False, "12:10") == []


def test_planned_outage_that_drags_on(h: Harness) -> None:
    h.storage.state.schedule = schedule({D16: day((960, 1080))})
    h.see_grid(True, "15:00")
    assert "не за графіком" not in h.see_grid(False, "15:55")[0]
    assert h.see_grid(False, "18:08") == []
    [late] = h.see_grid(False, "18:15")
    assert "Відключення не за графіком" in late and "немає з 15:55" in late
    assert h.see_grid(False, "18:20") == []


def test_screens(h: Harness) -> None:
    s = schedule({D16: day((360, 570), (990, 1170), as_of="09:43"), D17: day()})
    text = f.render_schedule(s, h.opts, at(D16, "14:30"))
    assert "<b>Сьогодні, 16.12</b>, станом на 09:43\n• з 06:00 до 09:30 (3 год 30 хв)" in text
    assert "✅ Відключень не заплановано" in text
    assert "До відключення: <b>2 год</b> (16:30)" in text
    assert "📡 Джерело: Львівобленерго (офіційне)" in text
    assert "До увімкнення: <b>2 год</b> (19:30)" in f.render_schedule(s, h.opts, at(D16, "17:30"))

    def summary(time: str, sched: o.Schedule | None) -> str:
        return f.render_all(make_snapshot(), h.opts, at(D16, time), sched)

    assert "Наступне відключення: <b>16:30</b> (через 2 год)" in summary("14:30", s)
    assert "Планове відключення до 19:30" in summary("17:30", s)
    assert "сьогодні й завтра не заплановано" in summary("20:00", s)
    assert "немає даних графіка" in summary("14:30", None)


def test_outage_group_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw, expected in (("", None), (" 3.1 ", "3.1")):
        monkeypatch.setenv("OUTAGE_GROUP", raw)
        assert _parse_outage_group() == expected
    monkeypatch.setenv("OUTAGE_GROUP", "7.1")
    with pytest.raises(ConfigError):
        _parse_outage_group()
