"""Inline keyboards and their callback payloads."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


class Nav(CallbackData, prefix="nav"):
    """Button payload: `view` is one of VIEW_BUTTONS, "schedule" or "menu"."""

    view: str


class LiveStop(CallbackData, prefix="live"):
    """The "stop" button under a live message."""


VIEW_BUTTONS: dict[str, str] = {
    "battery": "🔋 Батарея",
    "grid": "⚡ Мережа",
    "load": "🏠 Навантаження",
    "all": "📊 Все",
    "forecast": "⏳ Чи вистачить?",
}


SCHEDULE_BUTTON = "🗓 Графік"


def main_menu(with_schedule: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for view, label in VIEW_BUTTONS.items():
        kb.button(text=label, callback_data=Nav(view=view))
    if with_schedule:
        kb.button(text=SCHEDULE_BUTTON, callback_data=Nav(view="schedule"))
    kb.adjust(2)
    return kb.as_markup()


def view_menu(view: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Оновити", callback_data=Nav(view=view))
    kb.button(text="⬅️ Меню", callback_data=Nav(view="menu"))
    kb.adjust(2)
    return kb.as_markup()


def live_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⏹ Зупинити live", callback_data=LiveStop())
    return kb.as_markup()
