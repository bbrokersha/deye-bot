"""Will the battery last until the power is back? Pure functions, no I/O.

The estimate uses the energy above the inverter's shutdown level and the average
load of the last 20 minutes, so a kettle does not flip the answer by itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from deye_bot import metrics
from deye_bot.deye_client import Snapshot
from deye_bot.outage_schedule import GRACE, Outage, Schedule, local_date, timeline

LOAD_WINDOW = timedelta(minutes=20)
STALE_AFTER = timedelta(minutes=15)
HIGH_LOAD_REPEAT = timedelta(minutes=20)
# The power is still on this long into a planned outage: it may yet be cut.
# Later than that it is considered to have returned early.
LATE_CUT = timedelta(minutes=30)


@dataclass(frozen=True)
class LoadSample:
    at: datetime  # when the inverter measured it
    watts: float


@dataclass(frozen=True)
class Forecast:
    grid: Literal["on", "off", "unknown"]
    soc: float | None = None
    load_w: float | None = None  # average over LOAD_WINDOW
    samples: int = 0
    hours: float | None = None  # None: cannot be estimated, see `problem`
    # "stale" | "no_soc" | "no_load" | "idle_load"
    problem: str | None = None
    outage: Outage | None = None  # the planned outage the verdict is about
    # why there is no outage: "no_group" | "no_schedule" | "none_planned" |
    # "off_schedule" | "overdue" | "grid_unknown"
    note: str | None = None
    needed_hours: float | None = None
    enough: bool | None = None
    max_load_w: float | None = None  # the load that would last long enough


def data_time(snapshot: Snapshot) -> datetime:
    return snapshot.updated_at or snapshot.fetched_at


def is_stale(snapshot: Snapshot, now: datetime) -> bool:
    return snapshot.updated_at is not None and now - snapshot.updated_at >= STALE_AFTER


def current_load(snapshot: Snapshot, ups_key: str | None = None) -> float | None:
    """House consumption in W.

    ``consumptionPower`` already includes the UPS/backup output, so the two are
    never added. The larger one is taken in case a station fills only one.
    """
    values = [snapshot.consumption_power, metrics.ups_load_watts(snapshot, ups_key)]
    known = [v for v in values if v is not None]
    return max(0.0, *known) if known else None


def add_sample(samples: Sequence[LoadSample], at: datetime, watts: float | None) -> list[LoadSample]:
    """History of the last LOAD_WINDOW. The same cloud data is counted once."""
    kept = [s for s in samples if at - LOAD_WINDOW <= s.at <= at and not (watts is not None and s.at == at)]
    if watts is not None:
        kept.append(LoadSample(at, watts))
    return sorted(kept, key=lambda s: s.at)


def usable_wh(soc: float, capacity_kwh: float, min_soc: float, efficiency: float) -> float:
    """Energy that can still be drawn before the inverter shuts down."""
    return metrics.usable_energy_kwh(soc, capacity_kwh, min_soc, efficiency) * 1000


def outage_for(
    schedule: Schedule | None, tz: ZoneInfo, now: datetime, grid: str
) -> tuple[Outage | None, str | None]:
    """The planned outage the battery has to cover, or why there is none."""
    if grid == "unknown":
        return None, "grid_unknown"
    if schedule is None:
        return None, "no_schedule"
    outages = timeline(schedule.days, tz)
    today_known = local_date(now, tz) in schedule.days
    if grid == "off":
        for outage in outages:
            if outage.start - GRACE <= now < outage.end:
                return outage, None
        if not today_known:
            return None, "no_schedule"
        if any(o.end <= now <= o.end + GRACE for o in outages):
            return None, "overdue"
        return None, "off_schedule"
    for outage in outages:
        if outage.end > now and now < outage.start + LATE_CUT:
            return outage, None
    return None, "none_planned" if today_known else "no_schedule"


def make_forecast(
    snapshot: Snapshot,
    samples: Sequence[LoadSample],
    *,
    now: datetime,
    tz: ZoneInfo,
    schedule: Schedule | None,
    outage_group: str | None,
    capacity_kwh: float,
    min_soc: float,
    efficiency: float,
    grid_signal_key: str | None = None,
    ups_load_key: str | None = None,
) -> Forecast:
    grid = metrics.grid_status(snapshot, grid_signal_key).state
    if is_stale(snapshot, now):
        return Forecast(grid, soc=snapshot.battery_soc, problem="stale")
    soc = snapshot.battery_soc
    if soc is None:
        return Forecast(grid, problem="no_soc")

    history = add_sample(samples, data_time(snapshot), current_load(snapshot, ups_load_key))
    load = sum(s.watts for s in history) / len(history) if history else None

    energy = usable_wh(soc, capacity_kwh, min_soc, efficiency)
    hours, problem = None, None
    if energy <= 0:
        hours = 0.0
    elif load is None:
        problem = "no_load"
    elif load < metrics.IDLE_POWER_W:
        problem = "idle_load"
    else:
        hours = energy / load

    if outage_group is None:
        outage, note = None, "no_group"
    else:
        same_group = schedule if schedule and schedule.group == outage_group else None
        outage, note = outage_for(same_group, tz, now, grid)

    needed = enough = max_load = None
    if outage is not None:
        start = now if grid == "off" else max(outage.start, now)
        needed = (outage.end - start).total_seconds() / 3600
        if hours is not None:
            enough = hours >= needed
        if enough is False and energy > 0:
            max_load = float(int(energy / needed // 10) * 10)

    return Forecast(
        grid, soc, load, len(history), hours, problem, outage, note, needed, enough, max_load
    )


def check_high_load(
    watts: float, threshold: float, armed: bool, last_alert: datetime | None, now: datetime
) -> tuple[bool, bool]:
    """(send an alert, still armed).

    After an alert the next one needs both: the load has dropped to the threshold
    or below, and HIGH_LOAD_REPEAT has passed.
    """
    if watts <= threshold:
        return False, True
    if armed and (last_alert is None or now - last_alert >= HIGH_LOAD_REPEAT):
        return True, False
    return False, armed
