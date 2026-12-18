"""Planned outage schedule for Lviv: loading, parsing, fallback source, time math.

Main source: the backend of poweron.loe.lviv.ua (Lvivoblenergo, official but
undocumented). Menu items 238 "Today" and 256 "Tomorrow" hold the schedule as
text per group. The list endpoint used by the site itself weighs 2.7 MB and is
cached for up to 2 hours; single items are ~3 KB and not cached.

Fallback: github.com/yaroslav2901/OE_OUTAGE_DATA, a volunteer mirror (unofficial).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

LOE_TODAY_URL = "https://api.loe.lviv.ua/api/menu_items/238"
LOE_TOMORROW_URL = "https://api.loe.lviv.ua/api/menu_items/256"
MIRROR_URL = "https://raw.githubusercontent.com/yaroslav2901/OE_OUTAGE_DATA/main/data/Lvivoblenerho.json"

LOE, MIRROR = "loe", "mirror"
REFRESH_EVERY = timedelta(minutes=10)
# Switching is never exact to the minute: no "off schedule" warning this close to an interval.
GRACE = timedelta(minutes=10)
DAY_MIN = 24 * 60
_LONG_AGO = datetime.min.replace(tzinfo=timezone.utc)

# Minutes from local midnight: (960, 1080) = 16:00-18:00; the end may be 1440 (24:00).
Slot = tuple[int, int]


class ScheduleFormatError(Exception):
    """The source answered with something we cannot trust or understand."""


@dataclass(frozen=True)
class DaySchedule:
    slots: tuple[Slot, ...]  # empty = no outages planned
    as_of: datetime | None  # "станом на"
    source: str

    def to_json(self) -> dict[str, Any]:
        return {
            "slots": [list(s) for s in self.slots],
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "source": self.source,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> DaySchedule:
        as_of = data.get("as_of")
        return cls(
            slots=tuple((int(a), int(b)) for a, b in data["slots"]),
            as_of=datetime.fromisoformat(as_of) if as_of else None,
            source=str(data["source"]),
        )


Days = dict[date, DaySchedule]  # a missing day is not published


@dataclass(frozen=True)
class Schedule:
    group: str
    days: Days = field(default_factory=dict)
    attempted_at: datetime = _LONG_AGO  # last refresh, successful or not
    checked_at: datetime | None = None  # last successful refresh
    checked_via: str | None = None  # the source that answered then
    failed: bool = False  # the last refresh failed, `days` is the saved copy

    def to_json(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "days": {d.isoformat(): day.to_json() for d, day in self.days.items()},
            "attempted_at": self.attempted_at.isoformat(),
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
            "checked_via": self.checked_via,
            "failed": self.failed,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Schedule:
        checked_at = data.get("checked_at")
        return cls(
            group=str(data["group"]),
            days={date.fromisoformat(d): DaySchedule.from_json(day) for d, day in data["days"].items()},
            attempted_at=datetime.fromisoformat(data["attempted_at"]),
            checked_at=datetime.fromisoformat(checked_at) if checked_at else None,
            checked_via=data.get("checked_via"),
            failed=bool(data.get("failed", False)),
        )


def to_utc(day: date, minutes: int, tz: ZoneInfo) -> datetime:
    """Local wall-clock time (minutes from midnight of `day`) -> UTC, with DST."""
    wall = datetime(day.year, day.month, day.day) + timedelta(minutes=minutes)
    return wall.replace(tzinfo=tz).astimezone(timezone.utc)


def local_date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _minutes(text: str) -> int:
    hours, minutes = map(int, text.split(":"))
    total = hours * 60 + minutes
    if minutes >= 60 or total > DAY_MIN:
        raise ScheduleFormatError(f"bad time {text}")
    return total


def _date(text: str) -> date:
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError as exc:
        raise ScheduleFormatError(f"bad date {text}") from exc


def _normalize(slots: list[Slot]) -> tuple[Slot, ...]:
    """Sort and join touching slots."""
    out: list[Slot] = []
    for start, end in sorted(slots):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return tuple(out)


def parse_loe(item: Any, group: str, tz: ZoneInfo) -> tuple[date, DaySchedule] | None:
    """One menu item -> (date, schedule), or None when nothing is published yet.

    Wording: "Група 3.1. Електроенергії немає з 06:00 до 09:30, з 16:30 до 19:30."
             "Група 3.1. Електроенергія є."
    """
    raw = item.get("rawHtml") if isinstance(item, dict) else None
    if not isinstance(raw, str):
        raise ScheduleFormatError("rawHtml is missing")
    text = re.sub(r"<[^>]*>", "\n", raw).replace("&nbsp;", " ")
    if not text.strip():
        return None

    day = re.search(r"Графік погодинних відключень на (\d\d\.\d\d\.\d{4})", text)
    as_of = re.search(r"станом на (\d\d:\d\d) (\d\d\.\d\d\.\d{4})", text)
    prefix = f"Група {group}."
    line = next((ln.strip() for ln in text.split("\n") if ln.strip().startswith(prefix)), None)
    if day is None or line is None:
        raise ScheduleFormatError(f"no {f'group {group}' if day else 'date'} in the schedule")

    body = line[len(prefix):].strip()
    slots: list[Slot] = []
    if not re.fullmatch(r"Електроенергія є\.?", body):
        if not re.fullmatch(r"Електроенергії немає( з \d\d:\d\d до \d\d:\d\d,?)+\.?", body):
            raise ScheduleFormatError(f"unknown wording: {body[:80]}")
        found = [(_minutes(a), _minutes(b)) for a, b in re.findall(r"з (\d\d:\d\d) до (\d\d:\d\d)", body)]
        if any(start > end for start, end in found):
            raise ScheduleFormatError(f"reversed interval: {body[:80]}")
        slots = [(start, end) for start, end in found if start < end]
        # The operator has published broken schedules with only "з 00:00 до 00:00".
        if not slots:
            raise ScheduleFormatError("only zero-length intervals")

    stamp = to_utc(_date(as_of[2]), _minutes(as_of[1]), tz) if as_of else None
    return _date(day[1]), DaySchedule(_normalize(slots), stamp, LOE)


def parse_mirror(data: Any, group: str, tz: ZoneInfo) -> Days:
    """Hours "1".."24", each yes / no / first (first half off) / second (second half off)."""
    fact = data.get("fact") if isinstance(data, dict) else None
    if not isinstance(fact, dict) or not isinstance(fact.get("data"), dict):
        raise ScheduleFormatError("fact.data is missing")
    update = re.fullmatch(r"(\d\d\.\d\d\.\d{4}) (\d\d:\d\d)", str(fact.get("update") or ""))
    as_of = to_utc(_date(update[1]), _minutes(update[2]), tz) if update else None

    days: Days = {}
    for midnight, groups in fact["data"].items():
        hours = groups.get(f"GPV{group}") if isinstance(groups, dict) else None
        if not re.fullmatch(r"\d{10}", str(midnight)) or not isinstance(hours, dict):
            raise ScheduleFormatError(f"no group {group} in the mirror")
        slots: list[Slot] = []
        for hour in range(24):
            start, code = hour * 60, hours.get(str(hour + 1))
            if code == "no":
                slots.append((start, start + 60))
            elif code == "first":
                slots.append((start, start + 30))
            elif code == "second":
                slots.append((start + 30, start + 60))
            elif code != "yes":
                raise ScheduleFormatError(f"unknown hour code {code!r}")
        day = local_date(datetime.fromtimestamp(int(midnight), timezone.utc), tz)
        days[day] = DaySchedule(_normalize(slots), as_of, MIRROR)
    return days


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


class ScheduleClient:
    """Asks the official source first, then the mirror."""

    def __init__(self, group: str, tz: ZoneInfo, http: httpx.AsyncClient | None = None) -> None:
        self.group = group
        self._tz = tz
        self._http = http or httpx.AsyncClient(
            timeout=10, headers={"Accept": "application/json", "User-Agent": "deye-bot"}
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _json(self, url: str) -> Any:
        response = await self._http.get(url)
        response.raise_for_status()
        return response.json()

    async def _official(self, today: date) -> Days:
        first, second = await asyncio.gather(
            self._json(LOE_TODAY_URL), self._json(LOE_TOMORROW_URL), return_exceptions=True
        )
        if isinstance(first, BaseException):
            raise first
        days: Days = {}
        current = parse_loe(first, self.group, self._tz)
        if current is not None:
            # Shortly after midnight "Today" still holds yesterday; anything older is not live data.
            if current[0] < today - timedelta(days=1):
                raise ScheduleFormatError(f"outdated schedule for {current[0]}")
            days[current[0]] = current[1]
        try:
            if isinstance(second, BaseException):
                raise second
            following = parse_loe(second, self.group, self._tz)
        except (httpx.HTTPError, ValueError, ScheduleFormatError) as exc:
            log.warning("Tomorrow's schedule is unavailable: %s", exc)
            return days
        if following is not None:
            # Both items may hold the same date around midnight: the newer one wins.
            same = days.get(following[0])
            if same is None or (same.as_of or _LONG_AGO) <= (following[1].as_of or _LONG_AGO):
                days[following[0]] = following[1]
        return days

    async def _mirror(self, today: date) -> Days:
        days = parse_mirror(await self._json(MIRROR_URL), self.group, self._tz)
        if today not in days:
            raise ScheduleFormatError("the mirror has no schedule for today")
        return days

    async def load(self, now: datetime) -> tuple[str, Days] | None:
        """(source, days), or None when both sources failed."""
        today = local_date(now, self._tz)
        for source, fetch in ((LOE, self._official), (MIRROR, self._mirror)):
            try:
                return source, await fetch(today)
            except (httpx.HTTPError, ValueError, ScheduleFormatError) as exc:
                log.warning("Outage schedule: source %s failed: %s", source, exc or type(exc).__name__)
        return None


def merge_days(saved: Days, fresh: Days, today: date) -> Days:
    """Combine a saved schedule with a fresh answer.

    The official source always wins; the mirror replaces a saved day only with a
    newer version, so switching sources never brings an old schedule back.
    """
    merged = dict(saved)
    for day, item in fresh.items():
        old = merged.get(day)
        if old is None or item.source == LOE or (item.as_of or _LONG_AGO) > (old.as_of or _LONG_AGO):
            merged[day] = item
    # Yesterday is kept for outages that cross midnight.
    return {d: merged[d] for d in sorted(merged) if d >= today - timedelta(days=1)}


async def refresh_schedule(
    saved: Schedule | None, client: ScheduleClient, group: str, tz: ZoneInfo, now: datetime
) -> Schedule:
    """The saved schedule if it is fresh enough, otherwise a new one. Never raises on source errors."""
    base = saved if saved and saved.group == group else None  # the group was changed in .env
    if base and now - base.attempted_at < REFRESH_EVERY - timedelta(seconds=15):
        return base
    loaded = await client.load(now)
    source, fresh = loaded or (None, {})
    return Schedule(
        group=group,
        days=merge_days(base.days if base else {}, fresh, local_date(now, tz)),
        attempted_at=now,
        checked_at=now if loaded else (base.checked_at if base else None),
        checked_via=source if loaded else (base.checked_via if base else None),
        failed=loaded is None,
    )


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Outage:
    start: datetime
    end: datetime


def timeline(days: Days, tz: ZoneInfo) -> list[Outage]:
    """All known outages in time order; 22:00-24:00 and 00:00-01:30 become one."""
    out: list[Outage] = []
    for day in sorted(days):
        for first, last in days[day].slots:
            start, end = to_utc(day, first, tz), to_utc(day, last, tz)
            if out and start <= out[-1].end:
                out[-1] = Outage(out[-1].start, max(out[-1].end, end))
            else:
                out.append(Outage(start, end))
    return out


def upcoming(schedule: Schedule, tz: ZoneInfo, now: datetime) -> tuple[Outage | None, Outage | None]:
    """(planned outage in progress, the nearest one that has not started)."""
    outages = timeline(schedule.days, tz)
    current = next((o for o in outages if o.start <= now < o.end), None)
    following = next((o for o in outages if o.start > now), None)
    return current, following


def power_expected(schedule: Schedule | None, tz: ZoneInfo, at: datetime) -> bool | None:
    """Should there be power at `at`? None = no schedule for that day."""
    if schedule is None or local_date(at, tz) not in schedule.days:
        return None
    return not any(o.start - GRACE <= at <= o.end + GRACE for o in timeline(schedule.days, tz))
