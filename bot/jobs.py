import logging
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from bot.config import TG_TOKEN

logger = logging.getLogger("kira.jobs")

async def send_reminder(user_id: int, text: str) -> None:
    bot = Bot(token=TG_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        await bot.send_message(chat_id=user_id, text=f"🔔 **Напоминание:**\n{text}")
        logger.info("Успешно отправлено напоминание юзеру %s", user_id)
    except Exception as e:
        logger.error("Ошибка при отправке напоминания: %s", e)
    finally:
        await bot.session.close()

def register_morning(scheduler, bot: Bot) -> None:
    from apscheduler.jobstores.memory import MemoryJobStore
    from bot import config
    from bot.morning import deliver

    from bot.db import cleanup_business

    scheduler.add_jobstore(MemoryJobStore(), alias="daily")
    scheduler.add_job(
        cleanup_business, "cron", jobstore="daily", id="business_cleanup",
        hour=4, minute=15, timezone=config.MORNING_TIMEZONE, misfire_grace_time=3600,
    )
    if not config.MORNING_DIGEST_ENABLED:
        return

    async def send_daily() -> None:
        async def send(rich_message):
            return await bot.send_rich_message(
                chat_id=config.ALLOWED_USER_ID, rich_message=rich_message
            )

        await deliver(send)

    # Не сериализуем работающий Bot в SQL-хранилище напоминаний.
    hour, minute = map(int, config.MORNING_TIME.split(":"))
    scheduler.add_job(
        send_daily, "cron", jobstore="daily", id="morning_digest",
        hour=hour, minute=minute, timezone=config.MORNING_TIMEZONE,
        misfire_grace_time=900, coalesce=True, max_instances=1, replace_existing=True,
    )
