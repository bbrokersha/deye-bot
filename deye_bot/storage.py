"""Small persistent state in a JSON file.

Keeps what must survive a restart, so the bot neither repeats nor misses
notifications after the always-on task is restarted:

{
  "low_battery_threshold": 25,             // set with /threshold, null = from .env
  "grid_on": true,                         // last known grid state, null = unknown
  "grid_off_since": "2026-12-07T10:00:00+00:00",
  "low_battery_notified": false,
  "stale_notified": false,
  "live": {"123456789": {"message_id": 42, "started_at": "2026-12-07T10:00:00+00:00"}}
}
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class LiveSession:
    message_id: int
    started_at: datetime


@dataclass
class State:
    low_battery_threshold: int | None = None
    grid_on: bool | None = None
    grid_off_since: datetime | None = None
    low_battery_notified: bool = False
    stale_notified: bool = False
    live: dict[int, LiveSession] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["grid_off_since"] = _dt_out(self.grid_off_since)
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
        threshold = data.get("low_battery_threshold")
        grid_on = data.get("grid_on")
        return cls(
            low_battery_threshold=int(threshold) if threshold is not None else None,
            grid_on=bool(grid_on) if grid_on is not None else None,
            grid_off_since=_dt_in(data.get("grid_off_since")),
            low_battery_notified=bool(data.get("low_battery_notified", False)),
            stale_notified=bool(data.get("stale_notified", False)),
            live=live,
        )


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
