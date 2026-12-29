"""End-to-end routing through the aiogram Dispatcher with a fake Telegram session."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from deye_bot.handlers import AllowedChatsMiddleware, create_router
from deye_bot.keyboards import LiveStop, Nav
from deye_bot.monitor import LiveUpdater, Monitor, ScheduleMonitor
from deye_bot.storage import Storage
from tests.conftest import make_snapshot
from tests.test_monitor import FakeDeye

ALLOWED, STRANGER = 111, 999
DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


class RecordingSession(BaseSession):
    """Answers Telegram API calls locally and records them."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message(message_id=500 + len(self.calls), date=DATE,
                           chat=Chat(id=method.chat_id, type="private"), text=method.text)
        return True

    async def close(self) -> None:
        pass

    async def stream_content(self, *args: Any, **kwargs: Any):  # pragma: no cover
        raise NotImplementedError
        yield b""

    def of(self, kind: type) -> list[Any]:
        return [c for c in self.calls if isinstance(c, kind)]


@pytest.fixture
def env(settings, tmp_path: Path):
    session = RecordingSession()
    bot = Bot("42:TEST", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    deye = FakeDeye()
    deye.next = make_snapshot({"Grid Frequency": ("50", "Hz")}, battery_soc=64, purchase_power=300.0)
    storage = Storage(tmp_path / "state.json")

    dp = Dispatcher()
    dp.update.outer_middleware(AllowedChatsMiddleware(settings.allowed_chat_ids))
    dp.include_router(create_router())

    async def send(text: str) -> None:
        pass

    dp.workflow_data.update(
        deye=deye, settings=settings, storage=storage,
        monitor=Monitor(deye, storage, settings, send),
        live=LiveUpdater(bot, deye, storage, settings),
        outages=ScheduleMonitor(None, storage, settings, send),
    )
    return dp, bot, session, storage


_ids = iter(range(1, 10_000))


def msg_update(chat_id: int, text: str) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="U")
    message = Message(message_id=next(_ids), date=DATE, chat=Chat(id=chat_id, type="private"),
                      from_user=user, text=text)
    return Update(update_id=next(_ids), message=message)


def cb_update(chat_id: int, data: str, message_id: int = 7) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="U")
    message = Message(message_id=message_id, date=DATE, chat=Chat(id=chat_id, type="private"),
                      from_user=user, text="old")
    query = CallbackQuery(id=str(next(_ids)), from_user=user, chat_instance="c", message=message, data=data)
    return Update(update_id=next(_ids), callback_query=query)


async def test_start_shows_menu(env) -> None:
    dp, bot, session, _ = env
    await dp.feed_update(bot, msg_update(ALLOWED, "/start"))
    [sent] = session.of(SendMessage)
    buttons = [b.text for row in sent.reply_markup.inline_keyboard for b in row]
    assert buttons == ["🔋 Батарея", "⚡ Мережа", "🏠 Навантаження", "📊 Все", "⏳ Чи вистачить?"]


async def test_stranger_is_ignored(env) -> None:
    dp, bot, session, _ = env
    await dp.feed_update(bot, msg_update(STRANGER, "/start"))
    await dp.feed_update(bot, cb_update(STRANGER, Nav(view="battery").pack()))
    assert session.calls == []


@pytest.mark.parametrize("view, expected", [
    ("battery", "64%"), ("grid", "✅ є"), ("load", "Навантаження"), ("all", "Зведення"),
])
async def test_buttons_edit_message(env, view: str, expected: str) -> None:
    dp, bot, session, _ = env
    await dp.feed_update(bot, cb_update(ALLOWED, Nav(view=view).pack()))
    [edit] = session.of(EditMessageText)
    assert expected in edit.text and edit.message_id == 7
    assert session.of(AnswerCallbackQuery)


async def test_commands_for_views(env) -> None:
    dp, bot, session, _ = env
    await dp.feed_update(bot, msg_update(ALLOWED, "/grid"))
    assert "Мережа" in session.of(SendMessage)[0].text


async def test_threshold_command(env) -> None:
    dp, bot, session, storage = env
    await dp.feed_update(bot, msg_update(ALLOWED, "/threshold 25"))
    assert storage.state.low_battery_threshold == 25
    await dp.feed_update(bot, msg_update(ALLOWED, "/threshold"))
    await dp.feed_update(bot, msg_update(ALLOWED, "/threshold abc"))
    texts = [m.text for m in session.of(SendMessage)]
    assert "25%" in texts[0] and "<b>25%</b>" in texts[1] and "від 1 до 99" in texts[2]


async def test_live_and_stop(env) -> None:
    dp, bot, session, storage = env
    await dp.feed_update(bot, msg_update(ALLOWED, "/live"))
    assert ALLOWED in storage.state.live
    await dp.feed_update(bot, cb_update(ALLOWED, LiveStop().pack()))
    assert storage.state.live == {}
    await dp.feed_update(bot, msg_update(ALLOWED, "/stop"))
    assert "вимкнений" in session.of(SendMessage)[-1].text


async def test_schedule_button_and_screen(env, tmp_path: Path) -> None:
    from tests.conftest import NOW, make_settings
    from tests.test_outage_schedule import StubClient, day

    dp, bot, session, storage = env
    settings = make_settings(tmp_path, outage_group="3.1")

    async def send(text: str) -> None:
        pass

    client = StubClient({NOW.date(): day((960, 1080))})
    outages = ScheduleMonitor(client, storage, settings, send, clock=lambda: NOW)
    dp.workflow_data.update(settings=settings, outages=outages)

    await dp.feed_update(bot, msg_update(ALLOWED, "/start"))
    last_row = session.of(SendMessage)[0].reply_markup.inline_keyboard[-1]
    assert [b.text for b in last_row] == ["⏳ Чи вистачить?", "🗓 Графік"]
    await dp.feed_update(bot, cb_update(ALLOWED, last_row[-1].callback_data))
    assert "черга 3.1" in session.of(EditMessageText)[0].text
    await dp.feed_update(bot, msg_update(ALLOWED, "/schedule"))
    assert "черга 3.1" in session.of(SendMessage)[-1].text
    assert client.calls == 1


async def test_load_command_shows_view_or_sets_threshold(env) -> None:
    dp, bot, session, storage = env
    await dp.feed_update(bot, msg_update(ALLOWED, "/load"))
    await dp.feed_update(bot, msg_update(ALLOWED, "/load 2500"))
    await dp.feed_update(bot, msg_update(ALLOWED, "/load abc"))
    view, saved, wrong = [m.text for m in session.of(SendMessage)]
    assert "Споживання будинку" in view and "2,00 кВт" in view
    assert "2,50 кВт" in saved and "від 100 до 20000" in wrong
    assert Storage(storage.path).state.high_load_w == 2500
