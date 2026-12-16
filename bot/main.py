import asyncio
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, InputRichMessage

from bot import config, db, morning, secretary
from bot.jobs import register_morning
from bot.config import ALLOWED_USER_ID, TG_TOKEN
from bot.llm import ask_kira, AllProvidersFailed
from bot.security import WhitelistMiddleware
from bot.tools import TOOL_DESCRIPTIONS
from aiogram.utils.chat_action import ChatActionSender

from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from bot.config import DATABASE_URL

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("kira.main")

bot = Bot(token=TG_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
dp = Dispatcher()

# Вешаем whitelist и на сообщения, и на любые другие апдейты (на будущее,
# если добавишь кнопки/callback'и)
dp.update.outer_middleware(WhitelistMiddleware())
if config.BUSINESS_SECRETARY_ENABLED:
    dp.include_router(secretary.router)
    dp.message.register(secretary.tasks_command, Command("tasks"), F.chat.id == ALLOWED_USER_ID)


@dp.message(Command("morning"))
@dp.message(F.text.strip().lower().in_({"утро", "доброе утро"}))
async def cmd_morning(message: Message) -> None:
    status = await message.answer("🌅 Собираю утреннюю сводку, варю кофе...")
    try:
        async with ChatActionSender.typing(
            bot=bot, chat_id=message.chat.id, interval=4,
            message_thread_id=message.message_thread_id if message.is_topic_message else None,
        ):
            await morning.deliver(message.answer_rich, include_tasks=message.chat.id == ALLOWED_USER_ID)
    except Exception as exc:
        logger.error("Сбой утренней сводки (%s)", type(exc).__name__)
        error = "Кофе готов, а со сводкой я споткнулась. Попробуем ещё раз чуть позже?"
        try:
            await status.edit_text(error)
        except Exception:
            await message.answer(error)
        return

    try:
        await status.delete()
    except Exception as exc:
        logger.warning("Не удалось удалить статус (%s)", type(exc).__name__)


@dp.message(Command("clear", "reset"))
async def cmd_clear(message: Message) -> None:
    deleted = await db.clear_history(message.from_user.id)
    await message.answer(f"Готово, стёрла историю ({deleted} сообщений). Начинаем с чистого листа.")


@dp.message(F.text)
async def handle_message(message: Message, scheduler: AsyncIOScheduler) -> None:
    async def keep_typing():
        try:
            while True:
                await bot.send_chat_action(chat_id=message.chat.id, action="typing")
                await asyncio.sleep(4)
        except asyncio.CancelledError:
            # Сюда мы попадем, когда кто-то снаружи вызовет task.cancel()
            pass

    user_id = message.from_user.id
    user_text = message.text

    async def notify_tool(func_name: str):
        text = TOOL_DESCRIPTIONS.get(
            func_name,
            f"⚙️ Выполняю команду на сервере ({func_name})..."
        )
        await message.answer(text)
        await bot.send_chat_action(chat_id=message.chat.id, action="typing")

    typing_task = asyncio.create_task(keep_typing())

    try:
        history = await db.get_history(user_id)
        facts = await db.get_all_facts(user_id)
        reply_text = await ask_kira(
            history=history,
            facts=facts,
            user_message=user_text,
            user_id=user_id,
            scheduler=scheduler,
            on_tool_call=notify_tool
        )
        await db.save_message(user_id, "user", user_text)
        await db.save_message(user_id, "assistant", reply_text)

        await bot.send_rich_message(
            chat_id=message.chat.id,
            rich_message=InputRichMessage(markdown=reply_text),
        )
    except AllProvidersFailed:
        logger.exception("Все LLM-провайдеры недоступны")
        await message.answer("Все мои мозги сейчас недоступны, попробуй через пару минут.")
    except Exception as e:
        logger.exception("Ошибка при обработке сообщения")
        await message.answer(f"Блин, что-то сломалось. Ошибка: {e}")
    finally:
        typing_task.cancel()


async def main() -> None:
    await db.init_pool()

    jobstores = {
        'default': SQLAlchemyJobStore(url=DATABASE_URL)
    }

    scheduler = AsyncIOScheduler(jobstores=jobstores)
    register_morning(scheduler, bot)
    scheduler.start()
    logger.info("Кира проснулась и слушает Telegram (owner_id=%s)...", ALLOWED_USER_ID)
    try:
        await dp.start_polling(
            bot, scheduler=scheduler, allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        await secretary.shutdown()
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
