"""Telegram-бот для генерации плагинов AyuGram / exteraGram через индивидуальный Groq API key."""

import asyncio
import html
import logging
import os
from collections import OrderedDict

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

import database
import llm

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN. Добавь его в переменные окружения.")

router = Router()
log = logging.getLogger("plugin-bot")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

# Состояние хранится в памяти. После перезапуска пользователь может снова вызвать /connect.
awaiting_key: set[int] = set()
awaiting_edit: set[int] = set()
last_plugin: dict[int, str] = {}
by_message: OrderedDict[tuple[int, int], str] = OrderedDict()
locks: dict[int, asyncio.Lock] = {}

HELP = (
    "🧩 <b>Генератор плагинов AyuGram / exteraGram</b>\n\n"
    "1. Нажми /connect и подключи собственный Groq API key.\n"
    "2. Опиши нужный плагин обычным текстом.\n"
    "3. Получи файл <code>.plugin</code>.\n\n"
    "<b>Команды:</b>\n"
    "/connect — подключить Groq\n"
    "/disconnect — удалить сохранённый ключ\n"
    "/status — проверить подключение\n"
    "/new — начать новый плагин\n"
    "/edit описание — доработать последний плагин\n\n"
    "Ключ хранится в базе в зашифрованном виде. Не отправляй его другим людям. "
    "После получения ключа бот постарается удалить сообщение с ним из чата."
)

def kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✏️ Доработать", callback_data="edit"),
        InlineKeyboardButton(text="🆕 Новый плагин", callback_data="new"),
    ]])


def remember(chat_id: int, message_id: int, code: str) -> None:
    by_message[(chat_id, message_id)] = code
    while len(by_message) > 500:
        by_message.popitem(last=False)


async def keep_action(bot: Bot, chat_id: int, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4.5)
        except asyncio.TimeoutError:
            pass


async def build_and_send(message: Message, request: str, base_code: str | None) -> None:
    user = message.from_user
    if user is None:
        return
    lock = locks.setdefault(user.id, asyncio.Lock())
    if lock.locked():
        await message.answer("⏳ Предыдущий запрос ещё обрабатывается.")
        return

    api_key = database.get_api_key(user.id)
    if not api_key:
        await message.answer("Сначала подключи свой Groq API key командой /connect.")
        return

    async with lock:
        status = await message.answer("🛠 Дорабатываю плагин…" if base_code else "🛠 Генерирую плагин…")
        stop = asyncio.Event()
        action_task = asyncio.create_task(keep_action(message.bot, message.chat.id, stop))
        author = f"@{user.username}" if user.username else (user.full_name or "Telegram user")
        try:
            result = await llm.generate(
                request=request,
                api_key=api_key,
                author=author,
                current_code=base_code,
            )
        except llm.GroqError as exc:
            log.warning("Groq request failed for user_id=%s: %s", user.id, exc)
            await status.edit_text(
                "❌ Не удалось получить ответ от Groq:\n"
                f"<code>{html.escape(str(exc))[:700]}</code>\n\n"
                "Проверь ключ командой /status и доступность модели."
            )
            return
        except Exception:
            log.exception("Unexpected generation error for user_id=%s", user.id)
            await status.edit_text("❌ Внутренняя ошибка при генерации. Попробуй позже.")
            return
        finally:
            stop.set()
            await action_task

        meta = result.check.meta
        plugin_id = str(meta.get("__id__") or "generated_plugin")
        filename = f"{plugin_id}.plugin"
        caption = [
            f"🧩 <b>{html.escape(str(meta.get('__name__', plugin_id)))}</b> "
            f"v{html.escape(str(meta.get('__version__', '1.0')))}"
        ]
        if meta.get("__description__"):
            caption.append(html.escape(str(meta["__description__"]))[:300])
        if result.notes:
            caption.append("\n" + html.escape(result.notes)[:500])
        if not result.check.ok:
            caption.append("\n⚠️ <b>Проверка не пройдена:</b>\n" +
                           html.escape("\n".join(result.check.errors))[:300])
        elif result.check.warnings:
            caption.append("\nℹ️ " + html.escape("; ".join(result.check.warnings))[:200])

        doc = await message.answer_document(
            BufferedInputFile(result.code.encode("utf-8"), filename=filename),
            caption="\n".join(caption)[:1024],
            reply_markup=kb(),
        )
        await status.delete()
        last_plugin[user.id] = result.code
        remember(doc.chat.id, doc.message_id, result.code)
        log.info(
            "Generated plugin for user_id=%s plugin_id=%s ok=%s",
            user.id, plugin_id, result.check.ok,
        )


@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_start(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("connect"))
async def cmd_connect(message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    awaiting_key.add(user.id)
    await message.answer(
        "🔑 <b>Подключение Groq</b>\n\n"
        "1. Открой <a href=\"https://console.groq.com/keys\">Groq API Keys</a>.\n"
        "2. Войди в свой аккаунт и создай API key.\n"
        "3. Скопируй ключ и отправь его следующим сообщением сюда.\n\n"
        "Не публикуй ключ и не пересылай его другим людям. "
        "После получения бот попробует удалить сообщение с ключом. "
        "Если передумал, отправь /cancel."
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    user = message.from_user
    if user:
        awaiting_key.discard(user.id)
    await message.answer("Действие отменено.")


@router.message(Command("disconnect"))
async def cmd_disconnect(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    awaiting_key.discard(user.id)
    database.delete_api_key(user.id)
    await message.answer("Ключ удалён из базы бота.")


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    key = database.get_api_key(user.id)
    if not key:
        await message.answer("Groq не подключён. Используй /connect.")
        return
    try:
        model_ids = await llm.check_key(key)
        await message.answer(
            "✅ Ключ работает.\n"
            f"Модель генерации: <code>{html.escape(llm.MODEL)}</code>\n"
            f"Доступных моделей в ответе API: {len(model_ids)}"
        )
    except llm.GroqError as exc:
        await message.answer(f"❌ Проверка не пройдена: <code>{html.escape(str(exc))[:500]}</code>")


@router.message(Command("new"))
async def cmd_new(message: Message) -> None:
    user = message.from_user
    if user:
        last_plugin.pop(user.id, None)
        awaiting_edit.discard(user.id)
    await message.answer("🆕 Опиши новый плагин.")


@router.message(Command("edit"))
async def cmd_edit(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    code = last_plugin.get(user.id)
    if not code:
        await message.answer("Сначала создай плагин — отправь его описание.")
        return
    args = (message.text or "").partition(" ")[2].strip()
    if not args:
        awaiting_edit.add(user.id)
        await message.answer("✏️ Напиши, что изменить в последнем плагине.")
        return
    await build_and_send(message, args, code)


@router.callback_query(F.data == "edit")
async def cb_edit(cb: CallbackQuery) -> None:
    if not cb.message:
        await cb.answer()
        return
    code = by_message.get((cb.message.chat.id, cb.message.message_id)) or last_plugin.get(cb.from_user.id)
    if not code:
        await cb.answer("Плагин не найден. Возможно, бот перезапускался.", show_alert=True)
        return
    last_plugin[cb.from_user.id] = code
    awaiting_edit.add(cb.from_user.id)
    await cb.message.answer("✏️ Напиши, что изменить в этом плагине.")
    await cb.answer()


@router.callback_query(F.data == "new")
async def cb_new(cb: CallbackQuery) -> None:
    awaiting_edit.discard(cb.from_user.id)
    last_plugin.pop(cb.from_user.id, None)
    if cb.message:
        await cb.message.answer("🆕 Опиши новый плагин.")
    await cb.answer()


@router.message(F.document)
async def on_document(message: Message) -> None:
    user = message.from_user
    doc = message.document
    if not user or not doc or not doc.file_name or not doc.file_name.lower().endswith(".plugin"):
        return
    if doc.file_size and doc.file_size > 300_000:
        await message.answer("Файл слишком большой (максимум 300 КБ).")
        return
    file_obj = await message.bot.download(doc)
    if file_obj is None:
        await message.answer("Не удалось скачать файл.")
        return
    code = file_obj.read().decode("utf-8", errors="replace")
    last_plugin[user.id] = code
    remember(message.chat.id, message.message_id, code)
    if message.caption:
        await build_and_send(message, message.caption, code)
    else:
        awaiting_edit.add(user.id)
        await message.answer("📥 Плагин загружен. Напиши, что в нём изменить.")


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message) -> None:
    user = message.from_user
    if not user or not message.text:
        return
    uid = user.id

    if uid in awaiting_key:
        candidate = message.text.strip()
        # Не принимаем произвольные многострочные сообщения как ключ.
        if len(candidate) < 20 or len(candidate) > 300 or any(ch.isspace() for ch in candidate):
            await message.answer("Это не похоже на API key. Отправь ключ одной строкой или /cancel.")
            return
        try:
            await message.delete()
        except Exception:
            pass
        try:
            await llm.check_key(candidate)
            database.save_api_key(uid, candidate)
            awaiting_key.discard(uid)
            await message.answer("✅ Groq подключён. Теперь можешь описывать плагин.")
        except llm.GroqError as exc:
            await message.answer(
                "❌ Не удалось проверить ключ: "
                f"<code>{html.escape(str(exc))[:400]}</code>\n"
                "Создай новый ключ или проверь, что скопировал его полностью."
            )
        return

    base_code = None
    if message.reply_to_message:
        base_code = by_message.get((message.chat.id, message.reply_to_message.message_id))
    if base_code is None and uid in awaiting_edit:
        base_code = last_plugin.get(uid)
    awaiting_edit.discard(uid)

    await build_and_send(message, message.text, base_code)


async def main() -> None:
    database.init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    log.info("Bot started. Groq model: %s", llm.MODEL)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
