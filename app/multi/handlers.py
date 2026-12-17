"""Конструктор: кнопка «Создать личного бота(+500р)» в главном меню.

Любой пользователь подключает одного своего бота от @BotFather. Бот сразу
начинает работать как зеркало магазина на общей базе. За первого бота
на баланс один раз приходит 500 ₽.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import app.keyboards as kb
from app.config import ADMIN_IDS, SHOP_NAME, is_admin
from app.multi import registry
from app.multi.runtime import get_hub
from app.services.users import PERSONAL_BOT_BONUS, UserService

logger = logging.getLogger(__name__)
router = Router(name="bot_constructor")

TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
BOTFATHER_URL = "https://t.me/BotFather"


class ConstructorState(StatesGroup):
    waiting_token = State()


def looks_like_token(text: str | None) -> bool:
    return bool(TOKEN_RE.match((text or "").strip()))


def _bot_link(username: str) -> str:
    name = (username or "").lstrip("@")
    return f"@{name}" if name else "ваш бот"


def _money(amount: float) -> str:
    value = int(amount) if float(amount).is_integer() else amount
    return f"{value} ₽"


def bonus_offer_text() -> str:
    return (
        f"💰 <b>За создание личного бота: +{_money(PERSONAL_BOT_BONUS)}</b> на баланс.\n"
        "Начисляется один раз, когда бот подключён впервые. Замена токена сумму не повторяет."
    )


def constructor_keyboard(owner_bot: dict | None) -> InlineKeyboardMarkup:
    rows = []
    if owner_bot and owner_bot.get("is_active"):
        name = (owner_bot.get("bot_username") or "").lstrip("@")
        if name:
            rows.append([InlineKeyboardButton(text=f"Открыть @{name}", url=f"https://t.me/{name}")])
        rows.append([InlineKeyboardButton(text="🔁 Заменить токен", callback_data="ctor_connect")])
        rows.append([InlineKeyboardButton(text="⏸ Отключить бота", callback_data="ctor_off")])
    else:
        rows.append([InlineKeyboardButton(text="➕ Подключить бота", callback_data="ctor_connect")])
        rows.append([InlineKeyboardButton(text="Открыть @BotFather", url=BOTFATHER_URL)])
    rows.append([InlineKeyboardButton(text=kb.BTN_DISMISS, callback_data="nav_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def constructor_text(owner_bot: dict | None, *, offer_bonus: bool = False) -> str:
    if owner_bot and owner_bot.get("is_active"):
        return (
            "🤖 <b>Ваш личный бот</b>\n\n"
            f"{_bot_link(owner_bot.get('bot_username', ''))} работает как <b>{html.escape(SHOP_NAME)}</b>.\n"
            "Каталог, цены, балансы и заказы общие с основным ботом.\n\n"
            "Можно заменить токен или отключить бота."
        )
    bonus = f"{bonus_offer_text()}\n\n" if offer_bonus else ""
    return (
        "🤖 <b>Личный бот</b>\n\n"
        f"{bonus}"
        f"Подключите своего бота, и он станет полной копией <b>{html.escape(SHOP_NAME)}</b>: "
        "те же города, каталог, оплата и отзывы.\n\n"
        "Нужно две минуты: создать бота в @BotFather и прислать сюда токен.\n"
        "Один аккаунт — один бот."
    )


def instruction_text(*, offer_bonus: bool = False) -> str:
    bonus = f"{bonus_offer_text()}\n\n" if offer_bonus else ""
    return (
        f"{bonus}"
        "🛠 <b>Как создать бота</b>\n\n"
        "1. Нажмите <b>Открыть @BotFather</b> ниже и нажмите <b>Start</b>.\n"
        "2. Отправьте ему команду <code>/newbot</code>.\n"
        "3. Пришлите имя бота — его видно в шапке чата. Например: <i>Мой магазин</i>.\n"
        "4. Пришлите юзернейм латиницей, в конце обязательно <code>bot</code>. "
        "Например: <code>moy_magazin_bot</code>. Если занят — придумайте другой.\n"
        "5. BotFather пришлёт сообщение с токеном вида\n"
        "<code>1234567890:AAH...xyz</code>\n"
        "Скопируйте токен целиком.\n"
        "6. Вернитесь сюда и отправьте токен одним сообщением.\n\n"
        "Сообщение с токеном я сразу удалю. Никому больше токен не отправляйте: "
        "кто его знает, тот управляет ботом.\n\n"
        f"Передумали — нажмите <b>{html.escape(kb.BTN_DISMISS)}</b>."
    )


def instruction_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть @BotFather", url=BOTFATHER_URL)],
            [InlineKeyboardButton(text=kb.BTN_DISMISS, callback_data="nav_cancel")],
        ]
    )


def done_text(username: str, *, pending: bool = False, bonus: float = 0) -> str:
    if pending:
        status = (
            f"{_bot_link(username)} подключён и заработает в течение 20 секунд. "
            "Потом откройте его и нажмите Start."
        )
    else:
        status = (
            f"{_bot_link(username)} уже работает как <b>{html.escape(SHOP_NAME)}</b>. "
            "Откройте его и нажмите Start."
        )
    text = (
        "✅ <b>Личный бот запущен</b>\n\n"
        f"{status}\n\n"
        "<b>Что можно сделать в @BotFather</b>\n"
        "• <code>/setuserpic</code> — аватар бота\n"
        "• <code>/setdescription</code> — текст до нажатия Start\n"
        "• <code>/setabouttext</code> — описание в профиле бота\n\n"
        "Каталог, цены и заказы общие с основным магазином, настраивать ничего не нужно."
    )
    if bonus > 0:
        text += f"\n\n💰 За создание личного бота на баланс начислено <b>+{_money(bonus)}</b>. Один раз."
    return text


def _offer_bonus(user_id: int) -> bool:
    if registry.get_owner_bot(user_id) is not None:
        return False
    user = UserService.get_user(user_id) or {}
    return not user.get("personal_bot_bonus")


async def _unavailable(target: CallbackQuery | Message) -> None:
    text = "Конструктор ботов сейчас недоступен. Попробуйте позже."
    if isinstance(target, CallbackQuery):
        await target.answer(text, show_alert=True)
    else:
        await target.answer(text)


def _hub_ready():
    hub = get_hub()
    if hub is None or not hub.mirrors_enabled:
        return None
    return hub


@router.callback_query(F.data == "ctor_open")
async def ctor_open(callback: CallbackQuery, state: FSMContext) -> None:
    if _hub_ready() is None:
        await _unavailable(callback)
        return
    await state.set_state(None)
    owner_bot = registry.get_owner_bot(callback.from_user.id)
    offer = _offer_bonus(callback.from_user.id)
    text = constructor_text(owner_bot, offer_bonus=offer)
    markup = constructor_keyboard(owner_bot)
    try:
        await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        await callback.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(F.data == "ctor_connect")
async def ctor_connect(callback: CallbackQuery, state: FSMContext) -> None:
    if _hub_ready() is None:
        await _unavailable(callback)
        return
    await state.set_state(ConstructorState.waiting_token)
    await callback.message.answer(
        instruction_text(offer_bonus=_offer_bonus(callback.from_user.id)),
        reply_markup=instruction_keyboard(),
        disable_web_page_preview=True,
    )
    await callback.answer()


def _owner_label(owner_id, owner_username: str) -> str:
    name = (owner_username or "").lstrip("@")
    return f"@{html.escape(name)}" if name else "без юзернейма"


def admin_created_text(
    owner_id: int,
    owner_username: str,
    bot_username: str,
    *,
    replaced: bool = False,
    bonus: float = 0,
) -> str:
    title = "🔁 <b>Бот заменён</b>" if replaced else "🤖 <b>Создан новый бот</b>"
    total = len([row for row in registry.list_for_admin() if row.get("is_active")])
    text = (
        f"{title}\n\n"
        f"Бот: {_bot_link(bot_username)}\n"
        f"Владелец: {_owner_label(owner_id, owner_username)} (<code>{owner_id}</code>)\n\n"
        f"Активных ботов: <b>{total}</b>\n"
        "Все боты — админка → 🤖 Созданные боты"
    )
    if bonus > 0:
        text += f"\nЗа создание личного бота: <b>+{_money(bonus)}</b>"
    return text


async def _notify_admins(bot: Bot, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(int(admin_id), text)
        except Exception:
            logger.exception("Failed to notify admin %s about mirror bot", admin_id)


@router.message(ConstructorState.waiting_token, F.text)
async def ctor_token(message: Message, state: FSMContext, bot: Bot) -> None:
    text = (message.text or "").strip()
    if text in kb.CANCEL_TEXT_ALIASES:
        from app.utils import send_home_to_chat

        await send_home_to_chat(bot, message.chat.id, state=state)
        return
    if not looks_like_token(text):
        await message.answer(
            "Это не похоже на токен. Он выглядит так: <code>1234567890:AAH...xyz</code>.\n"
            "Скопируйте его из сообщения @BotFather целиком и пришлите ещё раз.",
            reply_markup=instruction_keyboard(),
        )
        return
    try:
        await message.delete()
    except Exception:
        pass

    hub = _hub_ready()
    if hub is None:
        await state.set_state(None)
        await _unavailable(message)
        return
    if hub.is_primary_token(text):
        await message.answer("Это токен основного магазина. Нужен токен вашего нового бота.")
        return

    probe = hub.make_probe(text)
    try:
        me = await probe.get_me()
    except Exception as exc:
        logger.info("constructor token rejected: %s", exc)
        await message.answer(
            "Telegram не принял токен. Проверьте, что скопировали его целиком, "
            "или выпустите новый в @BotFather: <code>/mybots</code> → бот → <b>API Token</b>.",
            reply_markup=instruction_keyboard(),
        )
        return
    finally:
        await probe.session.close()

    user = message.from_user
    previous = registry.get_owner_bot(user.id)
    old_token = None
    if previous and previous.get("is_active") and int(previous.get("bot_telegram_id") or 0) != int(me.id):
        old_token = registry.deactivate_owner(user.id)

    ok, note = registry.register(user.id, user.username or "", int(me.id), me.username or "", text)
    if not ok:
        await message.answer(f"❌ {note}")
        return
    bonus = {"granted": False, "credited": 0.0}
    if previous is None:
        bonus = UserService.grant_personal_bot_bonus(user.id)
    await state.set_state(None)
    await message.answer(
        done_text(me.username or "", pending=not hub.is_leader, bonus=float(bonus.get("credited") or 0)),
        reply_markup=constructor_keyboard(registry.get_owner_bot(user.id)),
    )

    async def _switch() -> None:
        if old_token:
            await hub.detach(old_token)
        await hub.attach(text)

    asyncio.create_task(_switch())
    await _notify_admins(
        bot,
        admin_created_text(
            user.id,
            user.username or "",
            me.username or "",
            replaced=bool(old_token),
            bonus=float(bonus.get("credited") or 0),
        ),
    )


@router.callback_query(F.data == "ctor_off")
async def ctor_off(callback: CallbackQuery) -> None:
    hub = _hub_ready()
    token = registry.deactivate_owner(callback.from_user.id)
    if not token:
        await callback.answer("Подключённого бота нет", show_alert=True)
        return
    if hub is not None:
        asyncio.create_task(hub.detach(token))
    await callback.message.answer(
        "⏸ Бот отключён от магазина. В Telegram он останется, но отвечать перестанет.\n"
        f"Подключить снова можно в любой момент кнопкой «{kb.BTN_CREATE_BOT}»."
    )
    await callback.answer("Отключено")


BOTS_PAGE_SIZE = 10


def admin_bots_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    rows = list(reversed(registry.list_for_admin()))
    active = [row for row in rows if row.get("is_active")]
    pages = max(1, (len(rows) + BOTS_PAGE_SIZE - 1) // BOTS_PAGE_SIZE)
    page = max(0, min(int(page), pages - 1))
    chunk = rows[page * BOTS_PAGE_SIZE:(page + 1) * BOTS_PAGE_SIZE]

    if not rows:
        text = "🤖 <b>Созданные боты</b>\n\nПока никто не создал бота."
    else:
        lines = [
            "🤖 <b>Созданные боты</b>",
            f"Активных: <b>{len(active)}</b> · всего: <b>{len(rows)}</b>",
            "",
        ]
        for index, row in enumerate(chunk, start=page * BOTS_PAGE_SIZE + 1):
            mark = "🟢" if row.get("is_active") else "⏸"
            created = f" · {row['created_at']}" if row.get("created_at") else ""
            lines.append(f"{index}. {mark} {_bot_link(row.get('bot_username', ''))}{created}")
            lines.append(
                f"    владелец {_owner_label(row.get('owner_telegram_id'), row.get('owner_username', ''))} "
                f"(<code>{row.get('owner_telegram_id')}</code>)"
            )
        text = "\n".join(lines)

    buttons = []
    for row in chunk:
        name = (row.get("bot_username") or "").lstrip("@")
        if not name:
            continue
        line = [InlineKeyboardButton(text=f"@{name}", url=f"https://t.me/{name}")]
        if row.get("is_active"):
            line.append(InlineKeyboardButton(text="⏸ Отключить", callback_data=f"adm_botoff_{row['owner_telegram_id']}_{page}"))
        buttons.append(line)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"adm_bots_{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="ignore"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"adm_bots_{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm_bots_{page}")])
    buttons.append([InlineKeyboardButton(text="🔙 Назад", callback_data="admin_back_main")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def _show_admin_bots(callback: CallbackQuery, page: int) -> None:
    text, markup = admin_bots_view(page)
    try:
        await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        await callback.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("adm_bots_"))
async def admin_bots_list(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Недоступно", show_alert=True)
        return
    try:
        page = int(callback.data.rsplit("_", 1)[1])
    except (TypeError, ValueError):
        page = 0
    await _show_admin_bots(callback, page)
    await callback.answer()


@router.callback_query(F.data.startswith("adm_botoff_"))
async def admin_bot_off(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Недоступно", show_alert=True)
        return
    try:
        _, _, owner_raw, page_raw = callback.data.split("_", 3)
        owner_id, page = int(owner_raw), int(page_raw)
    except (TypeError, ValueError):
        await callback.answer("Некорректная кнопка", show_alert=True)
        return
    token = registry.deactivate_owner(owner_id)
    hub = _hub_ready()
    if token and hub is not None:
        asyncio.create_task(hub.detach(token))
    await _show_admin_bots(callback, page)
    await callback.answer("Бот отключён" if token else "Бот уже был отключён")


@router.message(Command("bots"))
async def admin_bots(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    text, markup = admin_bots_view(0)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)
