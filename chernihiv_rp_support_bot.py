"""
Chernihiv RP Support Bot
Python 3.10+
Install: pip install -r requirements.txt
Run: python bot.py

Configure environment variables on Render or in a local .env file:
BOT_TOKEN
GROUP_ID=-1003287952590
COMPLAINT_THREAD_ID=<actual forum topic ID>
HELP_THREAD_ID=<actual forum topic ID>
DB_PATH=data/support.sqlite3

IMPORTANT:
- Revoke the bot token previously shared in chat using @BotFather /revoke.
- The links supplied for the forum topics may contain message IDs, not topic IDs.
  Set the actual Telegram message_thread_id values in the environment.
- The bot cannot message a user until that user has opened the bot and pressed /start.
- An administrator must also open the bot and press /start before using private replies.
"""

import asyncio
import html
import logging
import os
import sqlite3
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GROUP_ID = int(os.getenv("GROUP_ID", "-1003287952590"))
COMPLAINT_THREAD_ID = int(os.getenv("COMPLAINT_THREAD_ID", "0"))
HELP_THREAD_ID = int(os.getenv("HELP_THREAD_ID", "0"))
DB_PATH = Path(os.getenv("DB_PATH", "data/support.sqlite3"))

# Custom Telegram emoji IDs supplied by the project owner.
CUSTOM_EMOJI = {
    "telegram": "5330237710655306682",
    "warning": "5420323339723881652",
    "help": "5208614506099398888",
    "location": "5391032818111363540",
    "important": "5467774851374683584",
    "description": "5334882760735598374",
    "reply": "5303491544848834419",
    "new": "5945312890419419102",
    "done": "5208540237524911208",
    "sent": "5208788125857366775",
    "back": "5255703720078879038",
}


def tg_emoji(key: str, fallback: str) -> str:
    """Telegram HTML custom-emoji entity."""
    emoji_id = CUSTOM_EMOJI[key]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def esc(value: object) -> str:
    return html.escape(str(value if value is not None else "—"))


def category_title(category: str, number: int) -> str:
    if category == "complaint":
        return f"{tg_emoji('warning', '⚠️')} <b>ЖАЛОБА №{number}</b>"
    return f"{tg_emoji('help', '🔵')} <b>ПОМОЩЬ №{number}</b>"


# ------------------------- DATABASE -------------------------

def db_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def init_database() -> None:
    with db_connection() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS counters (
                category TEXT PRIMARY KEY,
                last_number INTEGER NOT NULL DEFAULT 0
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                number INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                full_name TEXT NOT NULL,
                telegram_username TEXT,
                game_username TEXT NOT NULL,
                location TEXT NOT NULL,
                description TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(category, number)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)


def create_request(data: dict, thread_id: int) -> tuple[int, int]:
    """Atomically allocate a category-specific number and save the request."""
    with db_connection() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO counters(category, last_number) VALUES (?, 0)",
            (data["category"],),
        )
        connection.execute(
            "UPDATE counters SET last_number = last_number + 1 WHERE category = ?",
            (data["category"],),
        )
        number = connection.execute(
            "SELECT last_number FROM counters WHERE category = ?",
            (data["category"],),
        ).fetchone()["last_number"]

        cursor = connection.execute("""
            INSERT INTO requests (
                category, number, user_id, full_name, telegram_username,
                game_username, location, description, thread_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            data["category"], number, data["user_id"], data["full_name"],
            data["telegram_username"], data["game_username"], data["location"],
            data["description"], thread_id,
        ))
        return cursor.lastrowid, number


def get_request(request_id: int) -> Optional[dict]:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM requests WHERE id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row else None


def save_reply(request_id: int, sender_id: int, role: str, message: str) -> None:
    with db_connection() as connection:
        connection.execute(
            """INSERT INTO replies(request_id, sender_id, sender_role, message)
               VALUES (?, ?, ?, ?)""",
            (request_id, sender_id, role, message),
        )


# ------------------------- FSM STATES -------------------------

class RequestForm(StatesGroup):
    location = State()
    game_username = State()
    telegram_username = State()
    description = State()


class AdminReply(StatesGroup):
    waiting_for_text = State()


class PlayerReply(StatesGroup):
    waiting_for_text = State()


# ------------------------- KEYBOARDS -------------------------

def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 ПОДАТЬ ЖАЛОБУ", callback_data="new:complaint")],
        [InlineKeyboardButton(text="🔵 СВЯЗАТЬСЯ С ХЕЛПЕРОМ", callback_data="new:help")],
    ])


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отменить обращение", callback_data="cancel")]
    ])


def admin_reply_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="💬 ОТВЕТИТЬ ИГРОКУ",
            callback_data=f"admin_reply:{request_id}",
        )]
    ])


def player_reply_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✉️ ОТВЕТИТЬ АДМИНИСТРАЦИИ",
            callback_data=f"player_reply:{request_id}",
        )]
    ])


# ------------------------- BOT SETUP -------------------------

if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN is not set. Add it as an environment variable or to .env."
    )

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("chernihiv_support")

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


# ------------------------- USER COMMANDS -------------------------

@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    text = (
        f"{tg_emoji('telegram', '📱')} <b>CHERNIHIV RP — SUPPORT</b>\n\n"
        "Добро пожаловать в службу поддержки!\n"
        "Выберите, с чем вам нужна помощь:\n\n"
        f"{tg_emoji('warning', '⚠️')} <b>Пожаловаться на игрока</b>\n"
        f"{tg_emoji('help', '🔵')} <b>Связаться с хелпером</b>\n\n"
        f"{tg_emoji('telegram', '📱')} В анкете обязательно укажите свой "
        "Telegram Username. Также бот сохранит ваш Telegram ID, чтобы "
        "администрация могла ответить вам."
    )
    await message.answer(text, reply_markup=main_menu())


@router.message(Command("cancel"))
async def command_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("❌ Заполнение отменено.", reply_markup=main_menu())


@router.callback_query(F.data == "cancel")
async def callback_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if call.message:
        await call.message.answer(
            "❌ Обращение отменено.",
            reply_markup=main_menu(),
        )
    await call.answer()


@router.callback_query(F.data.startswith("new:"))
async def start_request(call: CallbackQuery, state: FSMContext) -> None:
    category = call.data.split(":", 1)[1]
    if category not in ("complaint", "help"):
        await call.answer("Неизвестный раздел.", show_alert=True)
        return

    await state.clear()
    await state.update_data(
        category=category,
        user_id=call.from_user.id,
        full_name=call.from_user.full_name,
    )
    await state.set_state(RequestForm.location)

    await call.message.answer(
        f"{tg_emoji('location', '📍')} <b>Укажите место нахождения на сервере.</b>\n"
        "Например: центральная площадь, больница или автосалон.",
        reply_markup=cancel_keyboard(),
    )
    await call.answer()


@router.message(RequestForm.location)
async def form_location(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Пожалуйста, укажите место текстом.")
        return

    await state.update_data(location=value)
    await state.set_state(RequestForm.game_username)
    await message.answer(
        "🎮 <b>Укажите свой игровой Username.</b>",
        reply_markup=cancel_keyboard(),
    )


@router.message(RequestForm.game_username)
async def form_game_username(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Пожалуйста, укажите игровой Username.")
        return

    await state.update_data(game_username=value)
    await state.set_state(RequestForm.telegram_username)
    await message.answer(
        f"{tg_emoji('telegram', '📱')} <b>Укажите свой Telegram Username.</b>\n"
        "Например: @username\n"
        "Если у вас нет Username, напишите: нет",
        reply_markup=cancel_keyboard(),
    )


@router.message(RequestForm.telegram_username)
async def form_telegram_username(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer("Укажите Telegram Username или напишите «нет».")
        return

    if value.lower() not in ("нет", "нету", "no"):
        value = "@" + value.lstrip("@")

    await state.update_data(telegram_username=value)
    await state.set_state(RequestForm.description)
    await message.answer(
        f"{tg_emoji('description', '📝')} <b>Опишите ситуацию подробно.</b>\n"
        "Напишите, что произошло и какая помощь вам нужна.",
        reply_markup=cancel_keyboard(),
    )


@router.message(RequestForm.description)
async def form_description(message: Message, state: FSMContext) -> None:
    description = (message.text or "").strip()
    if len(description) < 5:
        await message.answer("Добавьте подробности (минимум 5 символов).")
        return

    data = await state.get_data()
    data["description"] = description

    thread_id = (
        COMPLAINT_THREAD_ID
        if data["category"] == "complaint"
        else HELP_THREAD_ID
    )
    if thread_id <= 0:
        await message.answer(
            "⚠️ Администратор ещё не настроил ID темы форума.\n"
            "Нужно указать COMPLAINT_THREAD_ID и HELP_THREAD_ID "
            "в переменных окружения Render."
        )
        await state.clear()
        return

    request_id, number = create_request(data, thread_id)
    title = category_title(data["category"], number)

    group_text = (
        f"{tg_emoji('new', '📩')} <b>НОВОЕ ОБРАЩЕНИЕ CHERNIHIV RP</b>\n\n"
        f"{title}\n\n"
        f"👤 <b>Игрок:</b> {esc(data['full_name'])}\n"
        f"🆔 <b>Telegram ID:</b> <code>{data['user_id']}</code>\n"
        f"{tg_emoji('telegram', '📱')} <b>Telegram Username:</b> "
        f"{esc(data['telegram_username'])}\n"
        f"🎮 <b>Игровой Username:</b> {esc(data['game_username'])}\n"
        f"{tg_emoji('location', '📍')} <b>Место нахождения:</b> "
        f"{esc(data['location'])}\n\n"
        f"{tg_emoji('description', '📝')} <b>Описание ситуации:</b>\n"
        f"{esc(description)}"
    )

    try:
        await bot.send_message(
            chat_id=GROUP_ID,
            message_thread_id=thread_id,
            text=group_text,
            reply_markup=admin_reply_keyboard(request_id),
        )
    except Exception:
        logger.exception("Could not post request to admin group")
        await message.answer(
            "❌ Не удалось отправить обращение администрации.\n"
            "Проверьте ID темы форума и права бота в группе. "
            "Обратитесь к администратору."
        )
        await state.clear()
        return

    await message.answer(
        f"{tg_emoji('sent', '✅')} <b>Ваше обращение отправлено!</b>\n\n"
        f"{title}\n"
        "Администрация сможет ответить вам здесь, в личном чате с ботом.",
        reply_markup=main_menu(),
    )
    await state.clear()


# ------------------------- ADMIN REPLIES -------------------------

async def is_group_admin(user_id: int) -> bool:
    member = await bot.get_chat_member(GROUP_ID, user_id)
    return member.status in ("administrator", "creator")


@router.callback_query(F.data.startswith("admin_reply:"))
async def begin_admin_reply(call: CallbackQuery, state: FSMContext) -> None:
    request_id = int(call.data.split(":", 1)[1])
    request = get_request(request_id)

    if not request:
        await call.answer("Обращение не найдено.", show_alert=True)
        return

    try:
        if not await is_group_admin(call.from_user.id):
            await call.answer(
                "Отвечать могут только администраторы группы.",
                show_alert=True,
            )
            return
    except Exception:
        logger.exception("Admin permission check failed")
        await call.answer("Не удалось проверить права администратора.", show_alert=True)
        return

    try:
        await bot.send_message(
            chat_id=call.from_user.id,
            text=(
                f"{tg_emoji('reply', '💬')} Вы отвечаете на "
                f"<b>{heading_for_request(request)}</b>.\n\n"
                "Отправьте текст ответа одним сообщением.\n"
                "Для отмены отправьте /cancel."
            ),
        )
    except Exception:
        await call.answer(
            "Сначала откройте личный чат с ботом и нажмите /start.",
            show_alert=True,
        )
        return

    await state.set_state(AdminReply.waiting_for_text)
    await state.update_data(request_id=request_id)
    await call.answer("Напишите ответ боту в личные сообщения.")


def heading_for_request(request: dict) -> str:
    return category_title(request["category"], request["number"])


@router.message(AdminReply.waiting_for_text)
async def send_admin_reply(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправьте ответ обычным текстовым сообщением.")
        return

    try:
        if not await is_group_admin(message.from_user.id):
            await state.clear()
            await message.answer("У вас нет прав администратора этой группы.")
            return
    except Exception:
        logger.exception("Admin permission re-check failed")
        await message.answer("Не удалось проверить права. Попробуйте позже.")
        return

    data = await state.get_data()
    request = get_request(int(data["request_id"]))
    if not request:
        await state.clear()
        await message.answer("Обращение не найдено.")
        return

    try:
        await bot.send_message(
            chat_id=request["user_id"],
            text=(
                f"{tg_emoji('reply', '💬')} <b>Ответ администрации Chernihiv RP</b>\n\n"
                f"<b>{heading_for_request(request)}</b>\n\n"
                f"{esc(text)}"
            ),
            reply_markup=player_reply_keyboard(request["id"]),
        )
        save_reply(request["id"], message.from_user.id, "admin", text)
    except Exception:
        logger.exception("Could not deliver admin reply")
        await message.answer(
            "❌ Не удалось доставить ответ. Возможно, игрок не запускал бота "
            "или заблокировал его."
        )
        await state.clear()
        return

    await message.answer("✅ Ответ отправлен игроку.")
    await state.clear()


# ------------------------- PLAYER REPLIES -------------------------

@router.callback_query(F.data.startswith("player_reply:"))
async def begin_player_reply(call: CallbackQuery, state: FSMContext) -> None:
    request_id = int(call.data.split(":", 1)[1])
    request = get_request(request_id)

    if not request or request["user_id"] != call.from_user.id:
        await call.answer("Это обращение не принадлежит вашему аккаунту.", show_alert=True)
        return

    await state.set_state(PlayerReply.waiting_for_text)
    await state.update_data(request_id=request_id)
    await call.message.answer(
        "✉️ Напишите сообщение администрации одним сообщением.\n"
        "Для отмены отправьте /cancel."
    )
    await call.answer()


@router.message(PlayerReply.waiting_for_text)
async def send_player_reply(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправьте текстовое сообщение.")
        return

    data = await state.get_data()
    request = get_request(int(data["request_id"]))

    if not request or request["user_id"] != message.from_user.id:
        await state.clear()
        await message.answer("Обращение не найдено.")
        return

    group_text = (
        f"✉️ <b>ОТВЕТ ИГРОКА — {heading_for_request(request)}</b>\n\n"
        f"👤 <b>Игрок:</b> {esc(request['full_name'])}\n"
        f"🎮 <b>Игровой Username:</b> {esc(request['game_username'])}\n"
        f"🆔 <b>Telegram ID:</b> <code>{request['user_id']}</code>\n\n"
        f"💬 <b>Сообщение:</b>\n{esc(text)}"
    )

    try:
        await bot.send_message(
            chat_id=GROUP_ID,
            message_thread_id=request["thread_id"],
            text=group_text,
            reply_markup=admin_reply_keyboard(request["id"]),
        )
        save_reply(request["id"], message.from_user.id, "player", text)
    except Exception:
        logger.exception("Could not send player reply to admin topic")
        await message.answer("❌ Не удалось отправить сообщение администрации.")
        await state.clear()
        return

    await message.answer("✅ Ваш ответ отправлен администрации.")
    await state.clear()


# ------------------------- FALLBACK -------------------------

@router.message()
async def fallback(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer(
            "Чтобы открыть меню поддержки, отправьте /start.",
            reply_markup=main_menu(),
        )


async def main() -> None:
    init_database()
    if COMPLAINT_THREAD_ID <= 0 or HELP_THREAD_ID <= 0:
        logger.warning(
            "Set COMPLAINT_THREAD_ID and HELP_THREAD_ID to actual forum topic IDs."
        )
    logger.info("Chernihiv RP Support Bot is starting")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
