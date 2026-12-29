"""Entry point: `python deye_bot/main.py` or `python -m deye_bot.main`."""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running this file directly (as a PythonAnywhere always-on task does):
# put the project root on sys.path so `import deye_bot` works.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import logging  # noqa: E402
from logging.handlers import RotatingFileHandler  # noqa: E402

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.client.default import DefaultBotProperties  # noqa: E402
from aiogram.enums import ParseMode  # noqa: E402
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError  # noqa: E402
from aiogram.types import BotCommand  # noqa: E402

from deye_bot.config import ConfigError, Settings, load_settings  # noqa: E402
from deye_bot.deye_client import DeyeClient  # noqa: E402
from deye_bot.handlers import AllowedChatsMiddleware, create_router  # noqa: E402
from deye_bot.monitor import LiveUpdater, Monitor, ScheduleMonitor, make_broadcaster  # noqa: E402
from deye_bot.outage_schedule import ScheduleClient  # noqa: E402
from deye_bot.storage import Storage  # noqa: E402

log = logging.getLogger("deye_bot")

BOT_COMMANDS = [
    BotCommand(command="start", description="Головне меню"),
    BotCommand(command="all", description="Зведення"),
    BotCommand(command="battery", description="Батарея"),
    BotCommand(command="grid", description="Мережа: чи є світло"),
    BotCommand(command="load", description="Навантаження; /load 2500 — поріг"),
    BotCommand(command="forecast", description="Чи вистачить батареї до світла"),
    BotCommand(command="schedule", description="Графік відключень"),
    BotCommand(command="live", description="Оновлювати щохвилини"),
    BotCommand(command="stop", description="Вимкнути live"),
    BotCommand(command="threshold", description="Поріг низького заряду, напр. /threshold 25"),
    BotCommand(command="help", description="Довідка"),
]


def setup_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    file_handler = RotatingFileHandler(
        settings.log_dir / "bot.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)

    root = logging.getLogger()
    root.handlers[:] = [file_handler, console]
    root.setLevel(settings.log_level)
    # httpx logs every request URL at INFO; keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def run(settings: Settings) -> None:
    bot = Bot(settings.telegram_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.update.outer_middleware(AllowedChatsMiddleware(settings.allowed_chat_ids))
    dp.include_router(create_router())

    storage = Storage(settings.data_dir / "state.json")

    async with DeyeClient(settings.deye, cache_ttl=settings.cache_ttl_seconds) as deye:
        send = make_broadcaster(bot, settings.allowed_chat_ids)
        monitor = Monitor(deye, storage, settings, send)
        group = settings.outage_group
        schedule_client = ScheduleClient(group, settings.timezone) if group else None
        outages = ScheduleMonitor(schedule_client, storage, settings, send)
        live = LiveUpdater(bot, deye, storage, settings)
        # Available to handlers as arguments with these names.
        dp.workflow_data.update(
            deye=deye, settings=settings, storage=storage, monitor=monitor, live=live, outages=outages
        )

        # Live sessions are stored, so /live keeps going after a restart.
        tasks = [
            asyncio.create_task(outages.run(), name="schedule"),
            asyncio.create_task(monitor.run(), name="monitor"),
            asyncio.create_task(live.run(), name="live"),
        ]
        try:
            try:
                await bot.set_my_commands(BOT_COMMANDS)
            except TelegramNetworkError as exc:
                # Not critical: polling below retries the network by itself.
                log.warning("Could not set bot commands: %s", exc)
            log.info("Bot started, allowed chats: %d", len(settings.allowed_chat_ids))
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if schedule_client is not None:
                await schedule_client.aclose()
            await bot.session.close()
            log.info("Bot stopped")


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    setup_logging(settings)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass
    except TelegramUnauthorizedError:
        log.error("Telegram rejected TELEGRAM_BOT_TOKEN: check the token from @BotFather in .env")
        sys.exit(2)
    except Exception:
        # Log the reason to the file, then exit non-zero so the
        # always-on task supervisor restarts the bot.
        log.exception("Bot crashed")
        sys.exit(1)


if __name__ == "__main__":
    main()
