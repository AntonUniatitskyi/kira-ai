"""Личный секретарь Telegram Business."""
import asyncio
import logging
import re
from datetime import UTC, datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (
    BusinessConnection, BusinessMessagesDeleted, CallbackQuery, InlineKeyboardButton,
    InlineKeyboardMarkup, LinkPreviewOptions, Message, ReplyParameters,
)

from bot import config, db, llm, morning
from bot.config import ALLOWED_USER_ID as OWNER

logger = logging.getLogger("kira.secretary")
router = Router()
ZONE = ZoneInfo(config.MORNING_TIMEZONE)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
MEDIA = {
    "photo": "фото", "video": "видео", "voice": "голосовое", "document": "документ",
    "sticker": "стикер", "video_note": "кружок", "animation": "анимация", "audio": "аудио",
    "contact": "контакт", "location": "геопозиция", "poll": "опрос", "story": "история",
}
_locks = [asyncio.Lock() for _ in range(64)]
_ai = asyncio.Semaphore(1)
_pending = {}
_running = set()


def clip(text, limit):
    raw = text.encode("utf-16-le")
    if len(raw) <= limit * 2:
        return text
    return raw[:2 * (limit - 1)].decode("utf-16-le", "ignore") + "…"


def stamp(date):
    return date.astimezone(ZONE).strftime("%d.%m %H:%M:%S")


def content(media, text):
    return " ".join(filter(None, (media, text))) or "[без текста]"


async def notify(bot, text, keyboard=None, quiet=True):
    while True:
        try:
            return await bot.send_message(
                chat_id=OWNER, text=escape(clip(text, 4096)), parse_mode="HTML",
                disable_notification=quiet, link_preview_options=NO_PREVIEW, reply_markup=keyboard,
            )
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except Exception as exc:
            logger.error("Уведомление не доставлено (%s)", type(exc).__name__)
            return None


def can_reply(event):
    return bool(event.rights.can_reply if event.rights is not None else event.can_reply)


@router.business_connection()
async def connection(event: BusinessConnection):
    if event.user.id != OWNER:
        return False
    await db.save_connection(event, can_reply(event))
    return event.is_enabled


async def permitted(bot, cid, chat):
    if not cid or chat in config.BUSINESS_IGNORE_CHAT_IDS:
        return False
    enabled = await db.connection_enabled(cid, OWNER)
    if enabled is None:
        return await connection(await bot.get_business_connection(cid))
    return enabled


@router.business_message()
async def incoming(message: Message):
    await record(message, False)


@router.edited_business_message()
async def edited(message: Message):
    await record(message, True)


async def record(m, edit):
    chat, cid = m.chat.id, m.business_connection_id
    when = (m.edit_date or datetime.now(UTC)) if edit else None
    async with _locks[chat % len(_locks)]:
        if not await permitted(m.bot, cid, chat):
            return
        sender = m.from_user
        own = bool(m.sender_business_bot or (sender and sender.id == OWNER))
        name = clip(sender.full_name if sender else m.chat.full_name or str(chat), 100)
        media = None if m.text else "[" + MEDIA.get(m.content_type, "вложение") + "]"
        text = m.text or m.caption or ""
        old = await db.record_business(
            chat, m.message_id, cid, sender.id if sender else None, name,
            "out" if own else "in", media, text, m.date, when,
        )
        if not edit:
            if config.BUSINESS_TRIAGE_ENABLED and not old:
                debounce(m.bot, chat, cid, m.message_id, own)
            return
        if old and old["media_type"] == media and old["text"] == text:
            return
    if not config.BUSINESS_LOG_EDITS_DELETES or (own and not config.BUSINESS_LOG_OWN_CHANGES):
        return
    before = (content(old["media_type"], old["text"]) if old else
              "Исходник недоступен (до запуска или старше срока хранения)")
    await notify(m.bot, (
        f"✏️ Изменено сообщение · {name} / {chat}\n"
        f"Отправлено: {stamp(m.date)}\nИзменено: {stamp(when)}\n\n"
        f"Было:\n{clip(before, 1900)}\n\nСтало:\n{clip(content(media, text), 1900)}"
    ))


@router.deleted_business_messages()
async def deleted(event: BusinessMessagesDeleted):
    chat, cid = event.chat.id, event.business_connection_id
    now = datetime.now(UTC)
    async with _locks[chat % len(_locks)]:
        if not await permitted(event.bot, cid, chat):
            return
        rows = await db.delete_business(chat, cid, event.message_ids, now)
    if not config.BUSINESS_LOG_EDITS_DELETES:
        return
    for row in rows:
        if row["direction"] == "out" and not config.BUSINESS_LOG_OWN_CHANGES:
            continue
        name = row["sender_name"] or event.chat.full_name or "Чат"
        header = f"🗑 Удалено сообщение · {clip(name, 100)} / {chat}\n"
        if row["created_at"]:
            header += f"Отправлено: {stamp(row['created_at'])}\n"
            body = content(row["media_type"], row["text"])
        else:
            body = f"№{row['message_id']} — не сохранилось в БД (было до запуска или очищено)"
        await notify(event.bot, header + f"Удалено: {stamp(now)}\n\n{body}")


def debounce(bot, chat, cid, mid, own):
    key = (chat, cid)
    first, task = _pending.pop(key, (mid, None))
    if task:
        task.cancel()
    if not own:
        task = asyncio.create_task(triage(bot, key, first, mid))
        _pending[key] = first, task
        _running.add(task)
        task.add_done_callback(_running.discard)


async def shutdown():
    tasks = list(_running)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


_HIDDEN = "[скрыто]"
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|access_token|auth|key|api_key|apikey|secret|password|passwd|"
    r"pwd|code|otp|session|sig|signature)=)[^&#\s]+"
)
_CREDENTIAL = re.compile(
    r"(\b(?:парол(?:ь|я|ем|ю)|токен|password|passwd|pwd|token|secret|bearer|"
    r"authorization|api[_ -]?(?:key|ключ(?:а|ом|у|е)?)|ключ(?:а|ом|у|е)?[ \t]+"
    r"(?:api|доступа|пароля)|(?:код|code|otp|pin|пин)(?=[ \t]*[:=]))\b"
    r"(?:[ \t]*[:=][ \t]*|[ \t]+)(?:bearer[ \t]+)?)"
    r'(?:"[^"\n]+"|[^\s,;]+)', re.I,
)
_OTP_CONTEXT = (
    r"\b(?:код|смс|sms|otp|pin|пин|пароль|подтвержд\w*|telegram|телеграм\w*|"
    r"верифиц\w*|верификаци\w*|code)\b"
)
_OTP = r"(?<!\w)\d{4,8}(?!\w|\.\d)"
_GAP = r"[ \t:—=-]*(?:(?:из|для|от|в|is|your)[ \t]+)?"


def _mask_plain(text):
    text = re.sub(r"(?<!\d)\d(?:[ \t-]?\d){12,18}(?!\d)", _HIDDEN, text)
    text = re.sub(
        rf"(?i)({_OTP_CONTEXT}{_GAP}){_OTP}", r"\1" + _HIDDEN, text,
    )
    text = re.sub(
        rf"(?i){_OTP}(?={_GAP}{_OTP_CONTEXT})", _HIDDEN, text,
    )
    text = _CREDENTIAL.sub(r"\1" + _HIDDEN, text)
    return re.sub(
        r"(?<![\w-])(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:sk-|ghp_)[\w-]+|"
        r"(?=[A-Za-z0-9_+!@#$%=-]*[A-Za-z])(?=[A-Za-z0-9_+!@#$%=-]*[0-9_+!@#$%=-])"
        r"[A-Za-z0-9_+!@#$%=-]{22,})",
        _HIDDEN, text,
    )


def mask(text):
    # Обрабатываем ссылки отдельно, чтобы пути и обычные параметры остались без изменений.
    parts = re.split(r"(https?://[^\s<>]+)", text, flags=re.I)
    for i, part in enumerate(parts):
        if i % 2:
            url, sep, fragment = part.partition("#")
            parts[i] = _QUERY_SECRET.sub(r"\1" + _HIDDEN, url) + sep + fragment
        else:
            parts[i] = _mask_plain(part)
    return "".join(parts)


PROMPT = """Разбери входящие сообщения. Верни JSON:
{"priority":"urgent|normal|low|noise","needs_reply":true,"summary":"одно короткое предложение по-русски",
"commitments":[{"text":"задача","due_hint":"срок или пустая строка"}],"drafts":["ответ","ответ"]}.
commitments: только конкретные договорённости, просьбы, дедлайны, иначе [].
drafts: если нужен ответ, 2–3 коротких живых варианта от лица владельца без канцелярита,
иначе []. Не придумывай факты или обещания."""


def validate(raw):
    obj = morning.json_object(raw)

    def field(value, limit):
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("некорректное поле")
        return clip(" ".join(value.split()), limit)

    priority, reply = obj["priority"], obj["needs_reply"]
    tasks = obj["commitments"]
    drafts = obj.get("drafts", []) if reply else []
    if (priority not in ("urgent", "normal", "low", "noise") or type(reply) is not bool
            or not isinstance(tasks, list) or not isinstance(drafts, list)):
        raise ValueError("некорректный триаж")
    drafts = [d for d in drafts if isinstance(d, str) and d.strip() and "\x00" not in d][:3]
    items = []
    for item in tasks:
        due = item["due_hint"]
        items.append((field(item["text"], 160), field(due, 60) if due else ""))
    return priority, field(obj["summary"], 250), items, [field(d, 350) for d in drafts]


def button(label, action, number):
    return InlineKeyboardButton(text=label, callback_data=f"sec:{action}:{number}")


async def triage(bot, key, first, last):
    chat, cid = key
    try:
        await asyncio.sleep(config.BUSINESS_DEBOUNCE_SECONDS)
        async with _ai:
            async with _locks[chat % len(_locks)]:
                if not await permitted(bot, cid, chat):
                    return
                rows = await db.business_batch(chat, cid, first, last)
            texts = [r["text"] for r in reversed(rows) if re.sub(
                r"[^\w]", "", r["text"].lower()
            ) not in {"", "ок", "ok", "окей", "спс", "ага", "угу", "спасибо"}]
            if not texts:
                return
            cleaned = mask("\n".join(texts))[-6000:]
            if not any(ch.isalnum() for ch in cleaned.replace(_HIDDEN, "")):
                return
            priority, summary, tasks, drafts = await llm.morning_json(
                PROMPT, {"messages": cleaned}, validate, max_tokens=850, private=True,
            )
        if priority == "noise" and not tasks:
            return
        _pending.pop(key, None)
        name = rows[0]["sender_name"]
        ids = await db.save_triage(chat, cid, rows[0]["message_id"], name, tasks, drafts)
        lines = [f"💬 {name} / {chat} · {priority}", summary]
        lines.extend(f"• {body} {due}".rstrip() for body, due in tasks[:5])
        if len(tasks) > 5:
            lines.append("Остальные — /tasks")
        lines.extend(f"{i}. {draft}" for i, draft in enumerate(drafts, 1))
        buttons = [button(f"Отправить {i}", "send", n) for i, n in enumerate(ids, 1)]
        keyboard = InlineKeyboardMarkup(inline_keyboard=(
            ([buttons] if buttons else []) + [[button("Пропустить", "skip", ids[0] if ids else 0)]]
        ))
        await notify(bot, "\n".join(lines), keyboard, quiet=priority != "urgent")
    except Exception as exc:
        logger.error("Сбой бизнес-триажа (%s)", type(exc).__name__)
    finally:
        if _pending.get(key, (None, None))[1] is asyncio.current_task():
            _pending.pop(key)


async def task_list():
    tasks = await db.active_tasks(10)
    if not tasks:
        return "Нет активных договорённостей.", None
    lines = ["📌 Активные договорённости"]
    buttons = []
    for i, task in enumerate(tasks, 1):
        lines.append(f"{i}. {task['sender_name']} · {task['text']} {task['due_hint'] or ''}".rstrip())
        buttons.append(button(f"✓ {i}", "done", task["id"]))
    return escape("\n".join(lines)), InlineKeyboardMarkup(
        inline_keyboard=[buttons[i:i+5] for i in range(0, len(buttons), 5)]
    )


async def tasks_command(message: Message):
    text, keyboard = await task_list()
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML", link_preview_options=NO_PREVIEW)


async def handle_draft(bot, action, number):
    if action == "skip" and not number:
        return "Пропущено."
    row = await db.pending_draft(number)
    if not row:
        return None
    if row["chat_id"] in config.BUSINESS_IGNORE_CHAT_IDS:
        return "Черновик недоступен."
    cid = row["business_connection_id"]
    if action == "send":
        current = await bot.get_business_connection(cid)
        if not await connection(current) or not can_reply(current):
            return "Нет права отвечать. Проверьте подключение Telegram Business."
    if not await db.close_drafts(row):
        return None
    if action == "skip":
        return "Пропущено."
    try:
        await bot.send_message(
            chat_id=row["chat_id"], business_connection_id=cid, text=row["draft_text"],
            reply_parameters=ReplyParameters(
                message_id=row["reply_to_message_id"], allow_sending_without_reply=True,
            ),
            parse_mode=None, link_preview_options=NO_PREVIEW,
        )
        await db.mark_sent(number)
    except Exception as exc:
        logger.error("Отправка черновика не подтверждена (%s)", type(exc).__name__)
        return "⚠️ Отправка не подтверждена. Проверьте чат. Повтор отключён во избежание дубля."
    return "✅ Отправлено\n" + row["draft_text"]


@router.callback_query(F.data.regexp(r"^sec:(send|skip|done):[0-9]{1,19}$"))
async def callback(query: CallbackQuery):
    if query.from_user.id != OWNER or not query.message or query.message.chat.id != OWNER:
        return
    _, action, number = query.data.split(":")
    await query.answer()
    try:
        if action == "done":
            await db.complete_task(int(number))
            text, keyboard = await task_list()
            await query.message.edit_text(
                text, reply_markup=keyboard, parse_mode="HTML", link_preview_options=NO_PREVIEW,
            )
            return
        result = await handle_draft(query.bot, action, int(number))
    except Exception as exc:
        logger.error("Ошибка кнопки секретаря (%s)", type(exc).__name__)
        await notify(query.bot, "Не удалось подтвердить действие. Проверьте чат и права подключения.")
        return
    if result is None:
        await notify(query.bot, "Карточка уже закрыта или срок хранения истёк.")
        return
    if result.startswith("Нет права"):
        await notify(query.bot, result)
        return
    try:
        await query.message.edit_text(escape(result), parse_mode="HTML", link_preview_options=NO_PREVIEW)
    except Exception:
        await notify(query.bot, result)
