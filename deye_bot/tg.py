"""Telegram helpers shared by handlers and background tasks."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

log = logging.getLogger(__name__)

# Errors after which a message can never be edited again.
_GONE_MARKERS = ("message to edit not found", "message can't be edited", "chat not found")


class MessageGone(Exception):
    """The message was deleted or can no longer be edited."""


async def edit_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Edit a message. Returns False if the text did not change.

    Telegram rejects an edit with identical content ("message is not
    modified"); that is not an error for us.
    """
    try:
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup
        )
    except TelegramBadRequest as exc:
        error = str(exc).lower()
        if "message is not modified" in error:
            return False
        if any(marker in error for marker in _GONE_MARKERS):
            raise MessageGone(str(exc)) from exc
        raise
    return True


async def broadcast(bot: Bot, chat_ids: Iterable[int], text: str) -> None:
    """Send a notification to every chat; one failing chat does not stop the rest."""
    for chat_id in chat_ids:
        try:
            await bot.send_message(chat_id, text)
        except TelegramAPIError as exc:
            log.error("Could not send notification to chat %s: %s", chat_id, exc)
