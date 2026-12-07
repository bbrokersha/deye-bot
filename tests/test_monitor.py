"""Tests for notifications and the /live updater."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from deye_bot.config import Settings
from deye_bot.deye_client import DeyeUnavailableError, Snapshot
from deye_bot.monitor import LiveUpdater, Monitor
from deye_bot.storage import LiveSession, Storage
from tests.conftest import NOW, make_snapshot

GRID_ON = {"Grid Frequency": ("50", "Hz")}
GRID_OFF = {"Grid Frequency": ("0", "Hz")}


class FakeDeye:
    def __init__(self) -> None:
        self.next: Snapshot | Exception | None = None
        self.last_snapshot: Snapshot | None = None
        self.calls = 0

    async def get_snapshot(self, *, force: bool = False) -> Snapshot:
        self.calls += 1
        if isinstance(self.next, Exception):
            raise self.next
        self.last_snapshot = self.next
        return self.next


class Harness:
    def __init__(self, settings: Settings, path: Path) -> None:
        self.deye = FakeDeye()
        self.path = path
        self.storage = Storage(path)
        self.sent: list[str] = []
        self.now = NOW

        async def send(text: str) -> None:
            self.sent.append(text)

        self.monitor = Monitor(self.deye, self.storage, settings, send, clock=lambda: self.now)

    async def check(self, snapshot: Snapshot | Exception) -> list[str]:
        self.sent.clear()
        self.deye.next = snapshot
        await self.monitor.check_once()
        return list(self.sent)

    def restart(self, settings: Settings) -> None:
        """Simulate a process restart: new objects, same state file."""
        last = self.deye.last_snapshot
        self.__init__(settings, self.path)
        self.deye.last_snapshot = last


@pytest.fixture
def h(settings: Settings, tmp_path: Path) -> Harness:
    return Harness(settings, tmp_path / "state.json")


async def test_grid_outage_and_return_notified_once(h: Harness, settings: Settings) -> None:
    assert await h.check(make_snapshot(GRID_ON)) == []  # first reading: no alert

    off = await h.check(make_snapshot(GRID_OFF, updated_at=NOW - timedelta(minutes=1)))
    assert len(off) == 1 and "Світло зникло" in off[0]
    assert await h.check(make_snapshot(GRID_OFF)) == []  # no repeat

    h.restart(settings)  # state survives the restart
    assert await h.check(make_snapshot(GRID_OFF)) == []

    h.now = NOW + timedelta(hours=2)
    back = await h.check(make_snapshot(GRID_ON, updated_at=h.now))
    assert len(back) == 1 and "Світло з'явилося" in back[0] and "Не було: 2 год 1 хв" in back[0]


async def test_unknown_grid_state_changes_nothing(h: Harness) -> None:
    await h.check(make_snapshot(GRID_ON))
    assert await h.check(make_snapshot(purchase_power=0.0)) == []
    assert h.storage.state.grid_on is True


async def test_low_battery_alert_with_hysteresis(h: Harness, settings: Settings) -> None:
    assert await h.check(make_snapshot(battery_soc=31)) == []
    alert = await h.check(make_snapshot(battery_soc=29))
    assert len(alert) == 1 and "нижче 30%" in alert[0]

    h.restart(settings)
    assert await h.check(make_snapshot(battery_soc=28)) == []
    assert await h.check(make_snapshot(battery_soc=31)) == []  # still within hysteresis
    assert await h.check(make_snapshot(battery_soc=29)) == []
    assert await h.check(make_snapshot(battery_soc=36)) == []  # re-armed
    assert len(await h.check(make_snapshot(battery_soc=29))) == 1


async def test_threshold_from_storage_wins(h: Harness) -> None:
    h.storage.state.low_battery_threshold = 20
    assert await h.check(make_snapshot(battery_soc=25)) == []
    assert len(await h.check(make_snapshot(battery_soc=19))) == 1


async def test_stale_data_and_cloud_outage(h: Harness) -> None:
    old = make_snapshot(updated_at=NOW - timedelta(minutes=20))
    stale = await h.check(old)
    assert len(stale) == 1 and "Немає даних" in stale[0]
    assert await h.check(DeyeUnavailableError("down")) == []  # already notified

    back = await h.check(make_snapshot(updated_at=NOW - timedelta(minutes=1)))
    assert len(back) == 1 and "знову надходять" in back[0]


async def test_cloud_down_long_enough_triggers_stale_alert(h: Harness) -> None:
    await h.check(make_snapshot(updated_at=NOW - timedelta(minutes=2)))
    h.now = NOW + timedelta(minutes=20)
    alerts = await h.check(DeyeUnavailableError("down"))
    assert len(alerts) == 1 and "Немає даних" in alerts[0]


# --------------------------------------------------------------------------- /live


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.edit_error: Exception | None = None
        self._next_id = 100

    async def send_message(self, chat_id: int, text: str, **_: object) -> SimpleNamespace:
        self.sent.append((chat_id, text))
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, *, text: str, chat_id: int, message_id: int, **_: object) -> None:
        if self.edit_error:
            raise self.edit_error
        if self.edits and self.edits[-1] == (chat_id, message_id, text):
            raise TelegramBadRequest(EditMessageText(text=text), "Bad Request: message is not modified")
        self.edits.append((chat_id, message_id, text))


@pytest.fixture
def live_env(settings: Settings, tmp_path: Path):
    bot, deye = FakeBot(), FakeDeye()
    deye.next = make_snapshot(battery_soc=77)
    clock = SimpleNamespace(now=NOW)
    storage = Storage(tmp_path / "state.json")
    live = LiveUpdater(bot, deye, storage, settings, clock=lambda: clock.now)
    return SimpleNamespace(bot=bot, deye=deye, storage=storage, live=live, clock=clock)


async def test_live_start_tick_and_stop(live_env) -> None:
    env = live_env
    await env.live.start(111)
    assert env.bot.sent and "77%" in env.bot.sent[0][1] and "Live" in env.bot.sent[0][1]
    assert Storage(env.storage.path).state.live[111].message_id == 101  # persisted

    await env.live.tick()
    await env.live.tick()  # same text -> "not modified" is swallowed
    assert len(env.bot.edits) == 1

    assert await env.live.stop(111) is True
    assert "Live зупинено" in env.bot.edits[-1][2]
    assert await env.live.stop(111) is False
    assert Storage(env.storage.path).state.live == {}


async def test_live_auto_stops_after_max_duration(live_env) -> None:
    env = live_env
    await env.live.start(111)
    env.clock.now = NOW + timedelta(hours=3)
    await env.live.tick()
    assert 111 not in env.live.sessions
    assert "вимкнено автоматично" in env.bot.edits[-1][2]


async def test_live_drops_deleted_message(live_env) -> None:
    env = live_env
    env.storage.state.live[111] = LiveSession(message_id=5, started_at=NOW)
    env.bot.edit_error = TelegramBadRequest(EditMessageText(text="x"), "Bad Request: message to edit not found")
    await env.live.tick()
    assert env.live.sessions == {}


async def test_live_survives_cloud_errors(live_env) -> None:
    env = live_env
    await env.live.start(111)
    env.deye.next = DeyeUnavailableError("down")
    await env.live.tick()
    assert "77%" in env.bot.edits[-1][2]  # last known data is shown
