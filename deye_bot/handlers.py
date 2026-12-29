"""Telegram commands, inline buttons and the chat whitelist."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message, TelegramObject

from deye_bot import formatters, keyboards
from deye_bot.config import Settings
from deye_bot.deye_client import DeyeClient, DeyeError
from deye_bot.keyboards import VIEW_BUTTONS, LiveStop, Nav
from deye_bot.monitor import LiveUpdater, Monitor, ScheduleMonitor
from deye_bot.storage import Storage
from deye_bot.tg import MessageGone, edit_message

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #


class AllowedChatsMiddleware(BaseMiddleware):
    """Silently drop every update that does not come from a whitelisted chat."""

    def __init__(self, allowed_chat_ids: frozenset[int]) -> None:
        self._allowed = allowed_chat_ids

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat = data.get("event_chat")
        if chat is None or chat.id not in self._allowed:
            user = data.get("event_from_user")
            log.warning(
                "Ignored update from chat %s (user %s)",
                getattr(chat, "id", None),
                getattr(user, "id", None),
            )
            return None
        return await handler(event, data)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


async def render_view(
    view: str, deye: DeyeClient, settings: Settings, storage: Storage, outages: ScheduleMonitor
) -> str:
    """Fetch data (cached) and build the text for a view. Never raises on cloud errors."""
    opts = formatters.DisplayOptions.from_settings(settings)
    schedule = await outages.update() if view in ("schedule", "all", "forecast") else None  # cached for 10 minutes
    if view == "schedule":
        if schedule is None:
            return "Графік не налаштовано: вкажіть OUTAGE_GROUP у файлі .env"
        return formatters.render_schedule(schedule, opts, off_schedule=storage.state.off_schedule)
    try:
        snapshot = await deye.get_snapshot()
    except Exception as exc:  # the bot must answer even if the cloud is down
        log.warning("Could not fetch Deye data: %s", exc, exc_info=not isinstance(exc, DeyeError))
        return formatters.render_error(exc)
    if view in ("all", "forecast"):
        return formatters.VIEWS[view](snapshot, opts, schedule=schedule, samples=storage.state.load_samples)
    if view == "load":
        return formatters.render_load(snapshot, opts, high_load_w=storage.state.high_load_w)
    return formatters.VIEWS[view](snapshot, opts)


async def safe_answer(callback: CallbackQuery, text: str | None = None) -> None:
    """Answer a callback query; ignore "query is too old" after slow requests."""
    try:
        await callback.answer(text)
    except TelegramBadRequest as exc:
        log.debug("Callback answer failed: %s", exc)


# --------------------------------------------------------------------------- #
# Menu and views
# --------------------------------------------------------------------------- #


async def cmd_start(message: Message, settings: Settings) -> None:
    menu = keyboards.main_menu(with_schedule=settings.outage_group is not None)
    await message.answer(formatters.MAIN_MENU_TEXT, reply_markup=menu)


async def cmd_help(message: Message) -> None:
    await message.answer(formatters.HELP_TEXT)


async def cmd_view(
    message: Message,
    command: CommandObject,
    deye: DeyeClient,
    settings: Settings,
    storage: Storage,
    outages: ScheduleMonitor,
) -> None:
    view = command.command.lower()
    text = await render_view(view, deye, settings, storage, outages)
    await message.answer(text, reply_markup=keyboards.view_menu(view))


async def on_menu(callback: CallbackQuery, bot: Bot, settings: Settings) -> None:
    menu = keyboards.main_menu(with_schedule=settings.outage_group is not None)
    if isinstance(callback.message, Message):
        try:
            await edit_message(
                bot, callback.message.chat.id, callback.message.message_id,
                formatters.MAIN_MENU_TEXT, menu,
            )
        except MessageGone:
            await bot.send_message(callback.message.chat.id, formatters.MAIN_MENU_TEXT, reply_markup=menu)
    await safe_answer(callback)


async def on_view(
    callback: CallbackQuery,
    callback_data: Nav,
    bot: Bot,
    deye: DeyeClient,
    settings: Settings,
    storage: Storage,
    outages: ScheduleMonitor,
) -> None:
    """A view button or "🔄 Оновити": redraw the same message with fresh data."""
    text = await render_view(callback_data.view, deye, settings, storage, outages)
    markup = keyboards.view_menu(callback_data.view)
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id

    if isinstance(callback.message, Message):
        try:
            changed = await edit_message(bot, chat_id, callback.message.message_id, text, markup)
            await safe_answer(callback, None if changed else "Нових даних ще немає")
            return
        except MessageGone:
            pass
    # The original message is too old or gone: send a new one instead.
    await safe_answer(callback)
    await bot.send_message(chat_id, text, reply_markup=markup)


# --------------------------------------------------------------------------- #
# /live, /stop
# --------------------------------------------------------------------------- #


async def cmd_live(message: Message, live: LiveUpdater) -> None:
    await live.start(message.chat.id)


async def cmd_stop(message: Message, live: LiveUpdater) -> None:
    if not await live.stop(message.chat.id):
        await message.answer("Live-режим і так вимкнений. Увімкнути: /live")


async def on_live_stop(callback: CallbackQuery, live: LiveUpdater) -> None:
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    stopped = await live.stop(chat_id)
    await safe_answer(callback, "Live зупинено" if stopped else "Live вже вимкнений")


# --------------------------------------------------------------------------- #
# /threshold
# --------------------------------------------------------------------------- #


async def cmd_threshold(message: Message, command: CommandObject, storage: Storage, monitor: Monitor) -> None:
    arg = (command.args or "").strip().rstrip("%")
    if not arg:
        await message.answer(
            f"Поріг сповіщення про низький заряд: <b>{monitor.threshold}%</b>\n"
            "Змінити: <code>/threshold 25</code>"
        )
        return
    if not arg.isdigit() or not 1 <= int(arg) <= 99:
        await message.answer("Вкажіть число від 1 до 99, наприклад: <code>/threshold 25</code>")
        return

    storage.state.low_battery_threshold = int(arg)
    # Re-arm the alert, so it fires for the new threshold if the battery is already below it.
    storage.state.low_battery_notified = False
    storage.save()
    await message.answer(f"✅ Поріг сповіщення змінено: <b>{arg}%</b>")


# --------------------------------------------------------------------------- #
# /load <watts>
# --------------------------------------------------------------------------- #


async def cmd_load_threshold(message: Message, command: CommandObject, storage: Storage) -> None:
    arg = (command.args or "").strip().lower().removesuffix("вт").removesuffix("w").strip()
    if not arg.isdecimal() or not 100 <= int(arg) <= 20000:
        await message.answer("Вкажіть поріг у ватах від 100 до 20000, наприклад: <code>/load 2500</code>")
        return
    storage.state.high_load_w = int(arg)
    storage.state.high_load_armed = True
    storage.state.high_load_at = None
    storage.save()
    await message.answer(f"✅ Поріг великого навантаження: <b>{formatters.format_power(int(arg))}</b>")


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #


def create_router() -> Router:
    """A new router with all handlers (a factory, so tests can build their own)."""
    router = Router(name="main")
    router.message.register(cmd_start, CommandStart())
    router.message.register(cmd_start, Command("menu"))
    router.message.register(cmd_help, Command("help"))
    # "/load 2500" sets the threshold, a bare "/load" falls through to the view.
    router.message.register(cmd_load_threshold, Command("load", magic=F.args))
    router.message.register(cmd_view, Command(*VIEW_BUTTONS, "schedule"))
    router.message.register(cmd_live, Command("live"))
    router.message.register(cmd_stop, Command("stop"))
    router.message.register(cmd_threshold, Command("threshold"))
    router.callback_query.register(on_menu, Nav.filter(F.view == "menu"))
    router.callback_query.register(on_view, Nav.filter(F.view.in_({*VIEW_BUTTONS, "schedule"})))
    router.callback_query.register(on_live_stop, LiveStop.filter())
    return router
