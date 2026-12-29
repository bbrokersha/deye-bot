"""Small persistent state in a JSON file.

Keeps what must survive a restart, so the bot neither repeats nor misses
notifications after the always-on task is restarted:

{
  "low_battery_threshold": 25,             // set with /threshold, null = from .env
  "grid_on": true,                         // last known grid state, null = unknown
  "grid_off_since": "2026-12-07T10:00:00+00:00",
  "low_battery_notified": false,
  "stale_notified": false,
  "off_schedule": false,                   // "off schedule" was reported for this outage
  "schedule": {...},                       // last outage schedule, see outage_schedule.Schedule
  "outage_notified": {...},                // what was announced about it, null = nothing yet
  "load_samples": [["2026-12-07T10:00:00+00:00", 450.0]],  // last 20 minutes of load
  "high_load_w": 2500,                     // set with /load, null = from .env
  "high_load_armed": true,                 // load dropped since the last high-load alert
  "high_load_at": null,                    // time of the last high-load alert
  "forecast_ok": false,                    // "will last" was true during this outage
  "forecast_warned": false,                // "will not last" was already sent
  "live": {"123456789": {"message_id": 42, "started_at": "2026-12-07T10:00:00+00:00"}}
}
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from deye_bot.forecast import LoadSample
from deye_bot.outage_schedule import Schedule, Slot

log = logging.getLogger(__name__)


@dataclass
class LiveSession:
    message_id: int
    started_at: datetime


@dataclass
class OutageNotified:
    """What was already announced about the outage schedule, so nothing is sent twice."""

    group: str
    days: dict[date, tuple[Slot, ...]] = field(default_factory=dict)  # slots the chat knows about
    off_for: datetime | None = None  # start of the outage already reminded about
    on_for: datetime | None = None  # end of the outage already reminded about

    def to_json(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "days": {d.isoformat(): [list(s) for s in slots] for d, slots in self.days.items()},
            "off_for": _dt_out(self.off_for),
            "on_for": _dt_out(self.on_for),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> OutageNotified:
        return cls(
            group=str(data["group"]),
            days={date.fromisoformat(d): tuple((int(a), int(b)) for a, b in s) for d, s in data["days"].items()},
            off_for=_dt_in(data.get("off_for")),
            on_for=_dt_in(data.get("on_for")),
        )


@dataclass
class State:
    low_battery_threshold: int | None = None
    grid_on: bool | None = None
    grid_off_since: datetime | None = None
    low_battery_notified: bool = False
    stale_notified: bool = False
    off_schedule: bool = False
    schedule: Schedule | None = None
    outage_notified: OutageNotified | None = None
    live: dict[int, LiveSession] = field(default_factory=dict)
    load_samples: list[LoadSample] = field(default_factory=list)
    high_load_w: int | None = None
    high_load_armed: bool = True
    high_load_at: datetime | None = None
    forecast_ok: bool = False
    forecast_warned: bool = False

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["grid_off_since"] = _dt_out(self.grid_off_since)
        data["load_samples"] = [[_dt_out(s.at), s.watts] for s in self.load_samples]
        data["high_load_at"] = _dt_out(self.high_load_at)
        data["schedule"] = self.schedule.to_json() if self.schedule else None
        data["outage_notified"] = self.outage_notified.to_json() if self.outage_notified else None
        data["live"] = {
            str(chat_id): {"message_id": s.message_id, "started_at": _dt_out(s.started_at)}
            for chat_id, s in self.live.items()
        }
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> State:
        live = {}
        for chat_id, item in (data.get("live") or {}).items():
            started = _dt_in(item.get("started_at"))
            if started is not None and item.get("message_id") is not None:
                live[int(chat_id)] = LiveSession(int(item["message_id"]), started)
        samples = []
        for item in data.get("load_samples") or []:
            at = _dt_in(item[0])
            if at is not None:
                samples.append(LoadSample(at, float(item[1])))
        high_load = data.get("high_load_w")
        threshold = data.get("low_battery_threshold")
        grid_on = data.get("grid_on")
        return cls(
            low_battery_threshold=int(threshold) if threshold is not None else None,
            grid_on=bool(grid_on) if grid_on is not None else None,
            grid_off_since=_dt_in(data.get("grid_off_since")),
            low_battery_notified=bool(data.get("low_battery_notified", False)),
            stale_notified=bool(data.get("stale_notified", False)),
            off_schedule=bool(data.get("off_schedule", False)),
            schedule=_optional(Schedule, data.get("schedule")),
            outage_notified=_optional(OutageNotified, data.get("outage_notified")),
            live=live,
            load_samples=samples,
            high_load_w=int(high_load) if high_load is not None else None,
            high_load_armed=bool(data.get("high_load_armed", True)),
            high_load_at=_dt_in(data.get("high_load_at")),
            forecast_ok=bool(data.get("forecast_ok", False)),
            forecast_warned=bool(data.get("forecast_warned", False)),
        )


def _optional(cls: Any, data: Any) -> Any:
    """A damaged schedule is downloaded again; it must not reset the rest of the state."""
    if not data:
        return None
    try:
        return cls.from_json(data)
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        log.warning("Saved %s is unreadable, ignoring it: %s", cls.__name__, exc)
        return None


def _dt_out(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _dt_in(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class Storage:
    """Loads the state once and writes it atomically on every `save()`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.state = self._load()

    def _load(self) -> State:
        if not self.path.exists():
            return State()
        try:
            return State.from_json(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # A broken file must not stop the bot: keep a copy and start clean.
            backup = self.path.with_suffix(".broken.json")
            log.error("State file %s is unreadable (%s), moved to %s", self.path, exc, backup)
            try:
                self.path.replace(backup)
            except OSError:
                pass
            return State()

    def save(self) -> None:
        """Write to a temp file and rename it, so a crash never leaves half a file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state.to_json(), ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
