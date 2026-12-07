"""Background tasks: notifications about events and the /live message."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from deye_bot import formatters, keyboards, metrics
from deye_bot.config import Settings
from deye_bot.deye_client import DeyeClient, DeyeError, Snapshot
from deye_bot.storage import LiveSession, Storage
from deye_bot.tg import MessageGone, broadcast, edit_message

log = logging.getLogger(__name__)

# After a low-battery alert, the next one is possible only once the charge
# has risen this many percent above the threshold (no alerts on 29/30/29%).
LOW_BATTERY_HYSTERESIS = 5


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _run_forever(name: str, interval: float, step: Callable[[], Awaitable[None]]) -> None:
    """Run `step` every `interval` seconds; an error in one step never stops the loop."""
    log.info("%s started (every %.0f s)", name, interval)
    while True:
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s step failed", name)
        await asyncio.sleep(interval)


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #


class Monitor:
    """Polls the station and sends a notification once per event."""

    def __init__(
        self,
        deye: DeyeClient,
        storage: Storage,
        settings: Settings,
        send: Callable[[str], Awaitable[None]],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._deye = deye
        self._storage = storage
        self._settings = settings
        self._send = send
        self._clock = clock
        self._opts = formatters.DisplayOptions.from_settings(settings)

    @property
    def threshold(self) -> int:
        return self._storage.state.low_battery_threshold or self._settings.low_battery_threshold

    async def run(self) -> None:
        await _run_forever("Monitor", self._settings.monitor_interval_seconds, self.check_once)

    async def check_once(self) -> None:
        try:
            fresh: Snapshot | None = await self._deye.get_snapshot()
        except DeyeError as exc:
            log.warning("Monitor could not fetch data: %s", exc)
            fresh = None

        before = self._storage.state.to_json()
        messages = self.evaluate(fresh, self._deye.last_snapshot, self._clock())
        if self._storage.state.to_json() != before:
            self._storage.save()
        for text in messages:
            await self._send(text)

    def evaluate(self, fresh: Snapshot | None, last: Snapshot | None, now: datetime) -> list[str]:
        """Compare new data with the saved state; update the state; return messages.

        `fresh` is None when the cloud request failed; `last` is the last
        successful snapshot (used to notice that data stopped coming).
        """
        messages: list[str] = []
        messages += self._check_stale(fresh or last, now, have_fresh=fresh is not None)
        if fresh is not None:
            messages += self._check_grid(fresh, now)
            messages += self._check_battery(fresh)
        return messages

    def _check_stale(self, snapshot: Snapshot | None, now: datetime, *, have_fresh: bool) -> list[str]:
        state = self._storage.state
        if snapshot is None or snapshot.updated_at is None:
            return []
        age = now - snapshot.updated_at
        limit = timedelta(minutes=self._settings.stale_alert_minutes)
        if age >= limit and not state.stale_notified:
            state.stale_notified = True
            return [formatters.notify_stale(snapshot.updated_at, self._opts, now)]
        if age < limit and state.stale_notified and have_fresh:
            state.stale_notified = False
            return [formatters.notify_data_back(snapshot, self._opts)]
        return []

    def _check_grid(self, snapshot: Snapshot, now: datetime) -> list[str]:
        state = self._storage.state
        status = metrics.grid_status(snapshot, self._settings.grid_signal_key)
        if status.state == "unknown":
            return []

        is_on = status.state == "on"
        at = snapshot.updated_at or now
        previous = state.grid_on
        state.grid_on = is_on

        if previous is None:
            # First reading (fresh install): remember it, but do not notify.
            state.grid_off_since = None if is_on else at
            return []
        if previous == is_on:
            return []
        if is_on:
            text = formatters.notify_grid_on(snapshot, self._opts, at, state.grid_off_since)
            state.grid_off_since = None
        else:
            state.grid_off_since = at
            text = formatters.notify_grid_off(snapshot, self._opts, at)
        log.info("Grid is now %s", "on" if is_on else "off")
        return [text]

    def _check_battery(self, snapshot: Snapshot) -> list[str]:
        state = self._storage.state
        soc = snapshot.battery_soc
        if soc is None:
            return []
        threshold = self.threshold
        if soc < threshold and not state.low_battery_notified:
            state.low_battery_notified = True
            log.info("Battery low: %.0f%% < %d%%", soc, threshold)
            return [formatters.notify_low_battery(snapshot, self._opts, threshold)]
        if soc >= threshold + LOW_BATTERY_HYSTERESIS and state.low_battery_notified:
            state.low_battery_notified = False
        return []


def make_broadcaster(bot: Bot, chat_ids: frozenset[int]) -> Callable[[str], Awaitable[None]]:
    async def send(text: str) -> None:
        await broadcast(bot, chat_ids, text)

    return send


# --------------------------------------------------------------------------- #
# /live
# --------------------------------------------------------------------------- #


class LiveUpdater:
    """Keeps one message per chat up to date, editing it at most once a minute."""

    def __init__(
        self,
        bot: Bot,
        deye: DeyeClient,
        storage: Storage,
        settings: Settings,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._bot = bot
        self._deye = deye
        self._storage = storage
        self._settings = settings
        self._clock = clock
        self._opts = formatters.DisplayOptions.from_settings(settings)

    @property
    def sessions(self) -> dict[int, LiveSession]:
        return self._storage.state.live

    async def run(self) -> None:
        await _run_forever("Live updater", self._settings.live_interval_seconds, self.tick)

    async def _text(self) -> str:
        try:
            snapshot = await self._deye.get_snapshot()
        except DeyeError as exc:
            snapshot = self._deye.last_snapshot
            if snapshot is None:
                return formatters.render_error(exc)
            log.warning("Live: using last known data: %s", exc)
        return formatters.render_live(snapshot, self._opts)

    async def start(self, chat_id: int) -> None:
        """Send a new live message (replacing a previous live session in this chat)."""
        if chat_id in self.sessions:
            await self.stop(chat_id, note="⏹ Live перенесено в нове повідомлення.")
        message = await self._bot.send_message(chat_id, await self._text(), reply_markup=keyboards.live_menu())
        self.sessions[chat_id] = LiveSession(message.message_id, self._clock())
        self._storage.save()

    async def stop(self, chat_id: int, note: str = "⏹ Live зупинено.") -> bool:
        """Stop updating; the message keeps the last data plus a note."""
        session = self.sessions.pop(chat_id, None)
        if session is None:
            return False
        self._storage.save()

        snapshot = self._deye.last_snapshot
        text = formatters.render_all(snapshot, self._opts) if snapshot else "Live"
        try:
            await edit_message(self._bot, chat_id, session.message_id, f"{text}\n\n{note}")
        except (MessageGone, TelegramAPIError) as exc:
            log.debug("Could not finalize live message: %s", exc)
        return True

    async def tick(self) -> None:
        if not self.sessions:
            return
        now = self._clock()
        max_age = timedelta(minutes=self._settings.live_max_minutes)
        text = None

        for chat_id, session in list(self.sessions.items()):
            if now - session.started_at >= max_age:
                hours = formatters.format_duration(max_age.total_seconds() / 3600)
                await self.stop(chat_id, note=f"⏹ Live вимкнено автоматично через {hours}. Увімкнути знову: /live")
                continue

            text = text or await self._text()  # one API call for all chats
            try:
                await edit_message(self._bot, chat_id, session.message_id, text, keyboards.live_menu())
            except MessageGone:
                log.info("Live message in chat %s is gone, stopping live", chat_id)
                self.sessions.pop(chat_id, None)
                self._storage.save()
            except TelegramAPIError as exc:
                log.warning("Live update failed in chat %s: %s", chat_id, exc)
