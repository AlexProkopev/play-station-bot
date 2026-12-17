"""Маршрутизация исходящих сообщений между основным ботом и зеркалами.

Клиент зеркала не нажимал Start в основном боте, поэтому сообщение ему
из админки или фонового воркера должно уйти через его бот. Уведомления
админу о действиях в созданном боте остаются в этом же боте: если исходный
удалят, админ продолжит получать город, оплату и споры там.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot
from aiogram.types import TelegramObject

logger = logging.getLogger(__name__)

_bots: dict[str, Bot] = {}
_primary_id: str | None = None
_primary_alive = True
_EVENT_CHAT: ContextVar[tuple[str, int] | None] = ContextVar("routing_event_chat", default=None)


def register_bot(bot: Bot, *, primary: bool = False) -> None:
    global _primary_id
    key = str(bot.id)
    _bots[key] = bot
    if primary:
        _primary_id = key


def unregister_bot(bot_id) -> None:
    key = str(bot_id)
    if key != _primary_id:
        _bots.pop(key, None)


def set_primary_alive(alive: bool) -> None:
    global _primary_alive
    _primary_alive = bool(alive)


def reset() -> None:
    global _primary_id, _primary_alive
    _bots.clear()
    _primary_id = None
    _primary_alive = True


def primary_bot() -> Bot | None:
    return _bots.get(_primary_id or "")


def live_bot(bot_id) -> Bot | None:
    return _bots.get(str(bot_id or ""))


def bot_count() -> int:
    return len(_bots)


def _admin_ids() -> set[int]:
    from app.config import ADMIN_IDS

    result = set()
    for value in ADMIN_IDS or []:
        try:
            result.add(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _user_bot_key(user_id: int) -> str:
    try:
        from app.services.users import UserService

        return str(UserService.user_last_bot_id(int(user_id)) or "").strip()
    except Exception:
        logger.exception("failed to read last bot for %s", user_id)
        return ""


def bot_id_for_user(user_id: int, default: int) -> int:
    """Бот, в чате которого сейчас живёт клиент (для FSM и сообщений)."""
    if len(_bots) < 2:
        return int(default)
    key = _user_bot_key(user_id)
    if key and key in _bots:
        return int(key)
    return int(default)


def pick_target(current: Bot, chat_id) -> Bot | None:
    """Другой бот, через который надо отправить сообщение, или None."""
    if len(_bots) < 2 or not isinstance(chat_id, int) or chat_id <= 0:
        return None
    current_key = str(current.id)
    if _EVENT_CHAT.get() == (current_key, chat_id):
        return None
    if chat_id in _admin_ids():
        return None
    key = _user_bot_key(chat_id)
    if key and key != current_key and key in _bots:
        return _bots[key]
    return None


class RoutingBot(Bot):
    async def __call__(self, method, request_timeout: Optional[int] = None):
        target = pick_target(self, getattr(method, "chat_id", None))
        if target is not None:
            return await Bot.__call__(target, method, request_timeout)
        return await super().__call__(method, request_timeout)


class EventChatMiddleware(BaseMiddleware):
    """Запоминает чат текущего апдейта: ответ в тот же чат не перенаправляется."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        bot = data.get("bot")
        chat = data.get("event_chat")
        token = None
        if bot is not None and chat is not None:
            token = _EVENT_CHAT.set((str(bot.id), int(chat.id)))
        try:
            return await handler(event, data)
        finally:
            if token is not None:
                _EVENT_CHAT.reset(token)


async def send_file(
    source_bot: Bot,
    chat_id: int,
    file_id: str,
    *,
    kind: str = "photo",
    caption: str | None = None,
    via: Bot | None = None,
):
    """Отправка файла по file_id, который знает только source_bot."""
    from io import BytesIO

    from aiogram.types import BufferedInputFile

    target = via or pick_target(source_bot, int(chat_id)) or source_bot
    method = "send_document" if kind == "document" else "send_photo"
    if str(target.id) == str(source_bot.id):
        return await getattr(target, method)(int(chat_id), file_id, caption=caption)
    buffer = BytesIO()
    await source_bot.download(file_id, destination=buffer)
    filename = "photo.jpg" if method == "send_photo" else "file"
    upload = BufferedInputFile(buffer.getvalue(), filename=filename)
    return await getattr(target, method)(int(chat_id), upload, caption=caption)


async def relay_message(source_bot: Bot, message, chat_id: int, *, reply_markup=None, header: str | None = None):
    """Копия сообщения в чужой чат, даже если чат принадлежит другому боту.

    copy/forward между разными ботами невозможны, поэтому медиа скачивается
    исходным ботом и загружается заново через бот получателя.
    """
    target = pick_target(source_bot, int(chat_id)) or source_bot
    if header:
        await target.send_message(int(chat_id), header)
    if str(target.id) == str(source_bot.id):
        return await message.copy_to(chat_id=int(chat_id), reply_markup=reply_markup)

    from aiogram.types import BufferedInputFile

    from app.services.broadcast import download_message_media, message_html, message_media_kind

    kind = message_media_kind(message)
    text = message_html(message) or (getattr(message, "html_caption", None) or "").strip() or None
    if kind in (None, "text"):
        return await target.send_message(int(chat_id), text or "—", reply_markup=reply_markup)
    item = await download_message_media(source_bot, message)
    file = BufferedInputFile(item["data"], filename=item["filename"])
    caption = (getattr(message, "html_caption", None) or "").strip() or None
    kwargs: dict[str, Any] = {"reply_markup": reply_markup}
    if caption and kind in {"photo", "video", "document", "animation", "audio", "voice"}:
        kwargs["caption"] = caption
    senders = {
        "photo": target.send_photo,
        "video": target.send_video,
        "animation": target.send_animation,
        "audio": target.send_audio,
        "voice": target.send_voice,
        "video_note": target.send_video_note,
        "sticker": target.send_sticker,
    }
    sender = senders.get(kind, target.send_document)
    if kind in {"video_note", "sticker"}:
        kwargs.pop("caption", None)
    return await sender(int(chat_id), file, **kwargs)
