"""Команды и кнопки доступны владельцу. Business-подключения проверяет secretary."""
import logging
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

from bot.config import ALLOWED_USER_ID, BUSINESS_SECRETARY_ENABLED

logger = logging.getLogger("kira.security")


class WhitelistMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: Dict[str, Any],
    ) -> Any:
        # Business-события идут только в secretary, где проверяется владелец подключения.
        if BUSINESS_SECRETARY_ENABLED and any((
            event.business_connection, event.business_message, event.edited_business_message,
            event.deleted_business_messages,
        )):
            return await handler(event, data)

        user = data.get("event_from_user")

        if user is None or user.id != ALLOWED_USER_ID:
            if user is not None:
                # Логируем сам факт попытки, но НЕ отвечаем этому пользователю
                logger.warning(
                    "Заблокирован чужой запрос: user_id=%s username=%s",
                    user.id,
                    user.username,
                )
            return  # молча игнорируем, дальше по цепочке не идём

        return await handler(event, data)
