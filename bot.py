"""Telegram-бот: собирает посты о питании и ЗОЖ, выбирает лучший, переписывает
под шаблон канала и публикует только после одобрения администратора."""
import asyncio
import html
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import ai
from collector import collect, prefilter
from config import load_settings, load_sources, load_template
from storage import Storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

settings = load_settings()
storage = Storage(settings.db_path)
bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

search_lock = asyncio.Lock()
awaiting_feedback: dict[int, int] = {}  # admin_id -> draft_id, ждём текст правок

is_admin = F.from_user.id == settings.admin_id


def keyboard(draft_id: int) -> InlineKeyboardMarkup:
    b = lambda text, action: InlineKeyboardButton(text=text, callback_data=f"{action}:{draft_id}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("✅ Опубликовать", "pub")],
        [b("🔄 Переписать", "redo"), b("✏️ Мои правки", "edit")],
        [b("⏭ Другой пост", "next"), b("❌ Отклонить", "drop")],
    ])


async def send_draft(draft_id: int, note: str = "") -> None:
    d = storage.get_draft(draft_id)
    header = f"📝 <b>Черновик #{draft_id}</b>\nИсточник: {html.escape(d['source_url'])}"
    if note:
        header += f"\n<i>{html.escape(note)}</i>"
    await bot.send_message(settings.admin_id, header, disable_web_page_preview=True)
    try:
        await bot.send_message(settings.admin_id, d["text"], reply_markup=keyboard(draft_id),
                               disable_web_page_preview=True)
    except TelegramBadRequest:
        # Claude ошибся в HTML-разметке — показываем как есть, без форматирования
        await bot.send_message(settings.admin_id, d["text"], parse_mode=None, reply_markup=keyboard(draft_id))


async def find_and_propose() -> None:
    """Полный цикл: сбор → фильтр → выбор Claude → переписывание → черновик админу."""
    if search_lock.locked():
        await bot.send_message(settings.admin_id, "⏳ Поиск уже идёт, подождите.")
        return
    async with search_lock:
        sources = load_sources()  # перечитываем, чтобы правки в sources.yaml работали без перезапуска
        posts = await collect(sources)
        candidates = prefilter(posts, sources, storage.is_seen)
        log.info("Собрано %d, после фильтра %d", len(posts), len(candidates))
        if not candidates:
            await bot.send_message(settings.admin_id,
                                   f"🤷 Собрано постов: {len(posts)}, но новых подходящих нет. Попробую позже.")
            return

        best = None
        if ai.available():
            try:
                idx, reason, rejected = await ai.pick_best(candidates)
                for i in rejected:
                    storage.mark_seen(candidates[i].uid)
                if idx < 0:
                    await bot.send_message(settings.admin_id,
                                           f"🤷 Claude не нашёл достойного поста.\n<i>{html.escape(reason)}</i>")
                    return
                best = candidates[idx]
                storage.mark_seen(best.uid)
                text = await ai.rewrite(best.text, load_template())
            except ai.AIUnavailable:
                best = None  # ключ отклонён — ниже возьмём пост без ИИ
            except ai.AIError as e:
                await bot.send_message(settings.admin_id, f"⚠️ {html.escape(str(e))}")
                return
        if best is None:
            best = candidates[0]  # фильтр уже отсортировал: лучший по теме, просмотрам и свежести
            storage.mark_seen(best.uid)
            text = html.escape(best.text[:3500])
            reason = (f"режим без ИИ ({ai.unavailable_reason()}): лучший по просмотрам и свежести. "
                      "Это исходный текст — перепишите его своими словами через «✏️ Мои правки» → ТЕКСТ: …")

        draft_id = storage.add_draft(best.uid, best.url, best.text, text)
        await send_draft(draft_id, note=f"Почему выбран: {reason}")


# ---------- команды ----------

@dp.message(Command("start"), is_admin)
async def cmd_start(m: Message):
    await m.answer(
        "Привет! Я ищу лучшие посты о питании и ЗОЖ, переписываю их под шаблон канала "
        "и публикую только после вашего одобрения.\n\n"
        "/find — найти пост прямо сейчас\n"
        "/sources — список источников\n"
        "/template — текущий шаблон"
    )


@dp.message(Command("find"), is_admin)
async def cmd_find(m: Message):
    await m.answer("🔎 Собираю и фильтрую посты, это займёт 1–2 минуты…")
    await find_and_propose()


@dp.message(Command("sources"), is_admin)
async def cmd_sources(m: Message):
    s = load_sources()
    tg = "\n".join(f"• @{c}" for c in s.telegram_channels) or "—"
    rss = "\n".join(f"• {html.escape(u)}" for u in s.rss_feeds) or "—"
    await m.answer(f"<b>Telegram:</b>\n{tg}\n\n<b>RSS:</b>\n{rss}\n\nМеняются в файле sources.yaml",
                   disable_web_page_preview=True)


@dp.message(Command("template"), is_admin)
async def cmd_template(m: Message):
    await m.answer(f"<pre>{html.escape(load_template())}</pre>\nМеняется в файле template.md")


# ---------- кнопки под черновиком ----------

async def _pending(cb: CallbackQuery):
    draft_id = int(cb.data.split(":")[1])
    d = storage.get_draft(draft_id)
    if not d or d["status"] != "pending":
        await cb.answer("Этот черновик уже обработан", show_alert=True)
        return None, None
    return draft_id, d


@dp.callback_query(F.data.startswith("pub:"), is_admin)
async def on_publish(cb: CallbackQuery):
    draft_id, d = await _pending(cb)
    if not d:
        return
    try:
        await bot.send_message(settings.channel_id, d["text"], disable_web_page_preview=True)
    except TelegramBadRequest as e:
        await cb.answer()
        await cb.message.answer(f"⚠️ Telegram не принял пост: {html.escape(str(e))}\n"
                                "Проверьте, что бот — админ канала, или нажмите «Переписать».")
        return
    storage.set_status(draft_id, "published")
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Опубликовано!")
    await cb.message.answer(f"✅ Черновик #{draft_id} опубликован в {html.escape(settings.channel_id)}")


@dp.callback_query(F.data.startswith("redo:"), is_admin)
async def on_redo(cb: CallbackQuery):
    draft_id, d = await _pending(cb)
    if not d:
        return
    if not ai.available():
        await cb.answer()
        await cb.message.answer("🤖 ИИ пока не подключён, переписать автоматически не могу.\nПришлите свой текст целиком, начав со слова <code>ТЕКСТ:</code>")
        return
    await cb.answer("Переписываю…")
    await cb.message.edit_reply_markup(reply_markup=None)
    try:
        text = await ai.rewrite(d["source_text"], load_template(), previous=d["text"])
    except ai.AIError as e:
        await cb.message.answer(f"⚠️ {html.escape(str(e))}", reply_markup=keyboard(draft_id))
        return
    storage.update_text(draft_id, text)
    await send_draft(draft_id, note="Новый вариант")


@dp.callback_query(F.data.startswith("edit:"), is_admin)
async def on_edit(cb: CallbackQuery):
    draft_id, d = await _pending(cb)
    if not d:
        return
    awaiting_feedback[cb.from_user.id] = draft_id
    await cb.answer()
    await cb.message.answer(
        "✏️ Напишите, что поменять (например: «короче, добавь рецепт, убери второй пункт»).\n"
        "Или пришлите готовый текст целиком, начав его со слова <code>ТЕКСТ:</code> — опубликую как есть."
    )


@dp.callback_query(F.data.startswith("next:"), is_admin)
async def on_next(cb: CallbackQuery):
    draft_id, d = await _pending(cb)
    if not d:
        return
    storage.set_status(draft_id, "rejected")
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Ищу другой пост…")
    await find_and_propose()


@dp.callback_query(F.data.startswith("drop:"), is_admin)
async def on_drop(cb: CallbackQuery):
    draft_id, d = await _pending(cb)
    if not d:
        return
    storage.set_status(draft_id, "rejected")
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Отклонено")


@dp.message(is_admin, F.text)
async def on_feedback(m: Message):
    draft_id = awaiting_feedback.pop(m.from_user.id, None)
    if draft_id is None:
        await m.answer("Команды: /find, /sources, /template")
        return
    d = storage.get_draft(draft_id)
    if not d or d["status"] != "pending":
        await m.answer("Этот черновик уже обработан.")
        return
    if m.text.strip().upper().startswith("ТЕКСТ:"):
        storage.update_text(draft_id, m.html_text.split(":", 1)[1].strip())
        await send_draft(draft_id, note="Ваш текст")
        return
    if not ai.available():
        awaiting_feedback[m.from_user.id] = draft_id
        await m.answer("🤖 ИИ пока не подключён, переписать автоматически не могу.\nПришлите свой текст целиком, начав со слова <code>ТЕКСТ:</code>")
        return
    await m.answer("🔄 Учитываю правки…")
    try:
        text = await ai.rewrite(d["source_text"], load_template(), feedback=m.text, previous=d["text"])
    except ai.AIError as e:
        await m.answer(f"⚠️ {html.escape(str(e))}")
        return
    storage.update_text(draft_id, text)
    await send_draft(draft_id, note="С учётом ваших правок")


@dp.message(F.chat.type == "private", ~is_admin)
async def on_stranger(m: Message):
    """Не админ: подсказываем его Telegram ID, чтобы владелец мог вписать его в ADMIN_ID."""
    log.info("Сообщение от не-админа id=%s", m.from_user.id)
    await m.answer(
        f"Ваш Telegram ID: <code>{m.from_user.id}</code>\n\n"
        "Если вы владелец этого бота — впишите это число в переменную ADMIN_ID "
        "и перезапустите бота. Остальным бот не отвечает."
    )


# ---------- расписание ----------

async def scheduler():
    if settings.check_interval_hours <= 0:
        return
    while True:
        try:
            await find_and_propose()
        except Exception:
            log.exception("Ошибка в плановом поиске")
        await asyncio.sleep(settings.check_interval_hours * 3600)


async def main():
    me = await bot.get_me()
    log.info("Бот @%s запущен. Админ: %s, канал: %s, ИИ: %s", me.username, settings.admin_id, settings.channel_id,
             "подключён" if ai.available() else f"нет ({ai.unavailable_reason()})")
    asyncio.create_task(scheduler())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
