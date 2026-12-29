"""Background tasks: notifications about events and the /live message."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from deye_bot import forecast, formatters, keyboards, metrics
from deye_bot.config import Settings
from deye_bot.deye_client import DeyeClient, DeyeError, Snapshot
from deye_bot.outage_schedule import (
    Schedule,
    ScheduleClient,
    Slot,
    local_date,
    power_expected,
    refresh_schedule,
    timeline,
    to_utc,
)
from deye_bot.storage import LiveSession, OutageNotified, Storage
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
            self._record_load(fresh)
            messages += self._check_grid(fresh, now)
            messages += self._check_battery(fresh)
            messages += self._check_high_load(fresh, now)
            messages += self._check_forecast(fresh, now)
        return messages

    def _record_load(self, snapshot: Snapshot) -> None:
        state = self._storage.state
        watts = forecast.current_load(snapshot, self._settings.ups_load_key)
        state.load_samples = forecast.add_sample(state.load_samples, forecast.data_time(snapshot), watts)

    def _forecast(self, snapshot: Snapshot, now: datetime) -> forecast.Forecast:
        state = self._storage.state
        return formatters.forecast_for(snapshot, self._opts, now, state.schedule, state.load_samples)

    def _check_high_load(self, snapshot: Snapshot, now: datetime) -> list[str]:
        state = self._storage.state
        grid = metrics.grid_status(snapshot, self._settings.grid_signal_key).state
        if grid == "on":
            state.high_load_armed = True
        watts = forecast.current_load(snapshot, self._settings.ups_load_key)
        if grid != "off" or watts is None or forecast.is_stale(snapshot, now):
            return []
        threshold = state.high_load_w or self._settings.high_load_w
        alert, state.high_load_armed = forecast.check_high_load(
            watts, threshold, state.high_load_armed, state.high_load_at, now
        )
        if not alert:
            return []
        state.high_load_at = now
        return [formatters.notify_high_load(watts, snapshot, self._opts, threshold)]

    def _check_forecast(self, snapshot: Snapshot, now: datetime) -> list[str]:
        """Tell once per outage that the battery no longer lasts until the power is back."""
        state = self._storage.state
        grid = metrics.grid_status(snapshot, self._settings.grid_signal_key).state
        if grid == "on":
            state.forecast_ok = state.forecast_warned = False
        if grid != "off":
            return []
        fc = self._forecast(snapshot, now)
        if fc.enough:
            state.forecast_ok = True
        elif fc.enough is False and state.forecast_ok and not state.forecast_warned:
            state.forecast_warned = True
            return [formatters.notify_forecast_short(fc, self._opts, now)]
        return []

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

        # Judged by the time of the inverter data, which reaches the cloud with a delay.
        group = self._settings.outage_group
        expected = power_expected(state.schedule, self._settings.timezone, at) if group else None
        fresh = now - at < timedelta(minutes=self._settings.stale_alert_minutes)
        off_schedule = not is_on and expected is True and fresh
        report = off_schedule and not state.off_schedule
        # An unknown schedule (None) neither raises nor clears the flag.
        if is_on or expected is False:
            state.off_schedule = False
        elif off_schedule:
            state.off_schedule = True

        if previous is None:
            # First reading (fresh install): remember it, but do not notify.
            state.grid_off_since = None if is_on else at
        if previous is None or previous == is_on:
            # Already off: e.g. the planned outage has ended but the power is not back.
            return [formatters.notify_off_schedule(state.grid_off_since, self._opts, now)] if report else []
        if is_on:
            text = formatters.notify_grid_on(snapshot, self._opts, at, state.grid_off_since)
            state.grid_off_since = None
        else:
            state.grid_off_since = at
            line = formatters.forecast_line(self._forecast(snapshot, now), self._opts, now)
            text = formatters.notify_grid_off(snapshot, self._opts, at, report, line)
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
# Outage schedule
# --------------------------------------------------------------------------- #


class ScheduleMonitor:
    """Keeps the outage schedule fresh, sends reminders and schedule changes."""

    def __init__(
        self,
        client: ScheduleClient | None,
        storage: Storage,
        settings: Settings,
        send: Callable[[str], Awaitable[None]],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._client = client  # None = OUTAGE_GROUP is not set
        self._storage = storage
        self._settings = settings
        self._send = send
        self._clock = clock
        self._opts = formatters.DisplayOptions.from_settings(settings)
        self._lock = asyncio.Lock()

    async def run(self) -> None:
        if self._client is not None:
            # Every minute, so reminders come on time; the sources are asked every 10 minutes.
            await _run_forever("Schedule monitor", 60, self.check_once)

    async def update(self) -> Schedule | None:
        """The current schedule, downloaded again if older than 10 minutes."""
        group = self._settings.outage_group
        if self._client is None or group is None:
            return None
        async with self._lock:
            state = self._storage.state
            schedule = await refresh_schedule(
                state.schedule, self._client, group, self._settings.timezone, self._clock()
            )
            if schedule is not state.schedule:
                state.schedule = schedule
                self._storage.save()
        return schedule

    async def check_once(self) -> None:
        await self.update()
        before = self._storage.state.outage_notified
        messages = self.evaluate(self._clock())
        if self._storage.state.outage_notified != before:
            self._storage.save()
        for text in messages:
            await self._send(text)

    def evaluate(self, now: datetime) -> list[str]:
        """Reminders and schedule changes to send now; updates what was announced."""
        state, tz = self._storage.state, self._settings.timezone
        schedule = state.schedule
        if schedule is None or schedule.group != self._settings.outage_group:
            return []
        known = state.outage_notified
        first_run = known is None or known.group != schedule.group
        if known is None or first_run:
            known = OutageNotified(schedule.group)
        messages: list[str] = []

        # New or changed schedule. Past hours do not matter: compare only what is ahead.
        def ahead(day: date, slots: tuple[Slot, ...]) -> list[tuple[datetime, datetime]]:
            ends = ((to_utc(day, a, tz), to_utc(day, b, tz)) for a, b in slots)
            return [(max(start, now), end) for start, end in ends if end > now]

        today = local_date(now, tz)
        days: dict[date, tuple[Slot, ...]] = {}
        for day in (today, today + timedelta(days=1)):
            before = known.days.get(day)
            item = schedule.days.get(day)
            if item is None:
                if before is not None:
                    days[day] = before
                continue
            days[day] = item.slots
            if first_run:
                continue  # a fresh install: remember, do not notify
            if before is None or ahead(day, before) != ahead(day, item.slots):
                messages.append(formatters.notify_schedule(schedule, day, before, self._opts, now))

        # Reminders, once per outage start and end.
        soon = now + timedelta(minutes=self._settings.outage_notify_before_min)
        off_for, on_for = known.off_for, known.on_for
        for outage in timeline(schedule.days, tz):
            if now < outage.start <= soon and off_for != outage.start:
                off_for = outage.start
                messages.append(formatters.notify_before_off(schedule, outage, self._opts, now))
            if outage.start <= now < outage.end <= soon and on_for != outage.end:
                on_for = outage.end
                messages.append(formatters.notify_before_on(schedule, outage, self._opts, now))

        state.outage_notified = OutageNotified(schedule.group, days, off_for, on_for)
        return messages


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
        state = self._storage.state
        return formatters.render_live(snapshot, self._opts, schedule=state.schedule, samples=state.load_samples)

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
        state = self._storage.state
        text = "Live"
        if snapshot:
            text = formatters.render_all(snapshot, self._opts, schedule=state.schedule, samples=state.load_samples)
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
