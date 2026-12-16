"""
Memory Engine. Хранит скользящее окно истории диалога в Postgres.
"""
import logging
from pathlib import Path
from typing import Optional

import asyncpg

from bot.config import DATABASE_URL, HISTORY_WINDOW

logger = logging.getLogger("kira.db")

_pool: Optional[asyncpg.Pool] = None


async def init_pool() -> None:
    global _pool
    _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)

    schema_path = Path(__file__).parent.parent / "sql" / "init.sql"
    schema_sql = schema_path.read_text(encoding="utf-8")

    async with _pool.acquire() as conn:
        await conn.execute(schema_sql)

    logger.info("Пул к Postgres создан, схема применена")


async def close_pool() -> None:
    if _pool is not None:
        await _pool.close()


def _get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Пул БД не инициализирован — вызови init_pool() при старте")
    return _pool


async def save_message(user_id: int, role: str, content: str) -> None:
    query = "INSERT INTO messages (user_id, role, content) VALUES ($1, $2, $3)"
    async with _get_pool().acquire() as conn:
        await conn.execute(query, user_id, role, content)


async def get_history(user_id: int, limit: int = HISTORY_WINDOW) -> list[dict]:
    """
    Возвращает последние `limit` реплик пользователя в ХРОНОЛОГИЧЕСКОМ
    порядке (старые -> новые), готовые к подстановке в messages[] для LLM.
    """
    query = """
        SELECT role, content
        FROM messages
        WHERE user_id = $1
        ORDER BY created_at DESC
        LIMIT $2
    """
    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(query, user_id, limit)

    # rows пришли в порядке "от новых к старым" — разворачиваем
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


async def clear_history(user_id: int) -> int:
    """Стирает всю историю пользователя. Возвращает число удалённых строк."""
    query = "DELETE FROM messages WHERE user_id = $1"
    async with _get_pool().acquire() as conn:
        result = await conn.execute(query, user_id)
    # asyncpg возвращает строку вида "DELETE 42"
    return int(result.split()[-1])

async def save_fact(user_id: int, key: str, value: str) -> None:
    """Сохраняет или перезаписывает факт о пользователе."""
    query = """
        INSERT INTO user_facts (user_id, key, value) 
        VALUES ($1, $2, $3)
        ON CONFLICT (user_id, key) 
        DO UPDATE SET 
            value = EXCLUDED.value,
            updated_at = CURRENT_TIMESTAMP;
    """
    async with _get_pool().acquire() as conn:
        await conn.execute(query, user_id, key, value)


async def get_all_facts(user_id: int) -> dict:
    """Возвращает все сохраненные факты пользователя в виде словаря."""
    query = "SELECT key, value FROM user_facts WHERE user_id = $1"

    async with _get_pool().acquire() as conn:
        rows = await conn.fetch(query, user_id)

    # Генератор словаря элегантно превращает список asyncpg.Record в обычный dict
    return {row["key"]: row["value"] for row in rows}


async def sent_news(hashes: list[str]) -> set[str]:
    rows = await _get_pool().fetch(
        "SELECT url_hash FROM morning_sent_news WHERE url_hash = ANY($1::text[])", hashes
    )
    return {row["url_hash"] for row in rows}


async def mark_news_sent(items: list[tuple[str, str]]) -> None:
    await _get_pool().executemany(
        """INSERT INTO morning_sent_news (url_hash, category)
           VALUES ($1, $2) ON CONFLICT DO NOTHING""",
        items,
    )


async def save_connection(connection, can_reply):
    await _get_pool().execute("""
        INSERT INTO business_connections
            (business_connection_id,user_chat_id,owner_id,can_reply,is_enabled)
        VALUES ($1,$2,$3,$4,$5)
        ON CONFLICT (business_connection_id) DO UPDATE SET
            user_chat_id=excluded.user_chat_id, owner_id=excluded.owner_id,
            can_reply=excluded.can_reply, is_enabled=excluded.is_enabled, updated_at=now()
    """, connection.id, connection.user_chat_id, connection.user.id, can_reply, connection.is_enabled)


async def connection_enabled(cid, owner):
    return await _get_pool().fetchval("""
        SELECT is_enabled FROM business_connections WHERE business_connection_id=$1 AND owner_id=$2
    """, cid, owner)


async def record_business(chat, mid, cid, sender, name, direction, media, text, date, edited):
    async with _get_pool().acquire() as conn, conn.transaction():
        old = await conn.fetchrow("""
            SELECT * FROM business_messages WHERE chat_id=$1 AND message_id=$2
              AND business_connection_id=$3 FOR UPDATE
        """, chat, mid, cid)
        await conn.execute("""
            INSERT INTO business_messages
                (chat_id,message_id,business_connection_id,sender_id,sender_name,
                 direction,media_type,text,created_at,edited_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            ON CONFLICT (chat_id,message_id) DO UPDATE SET
                text=excluded.text, media_type=excluded.media_type, edited_at=excluded.edited_at
            WHERE excluded.edited_at IS NOT NULL
              AND business_messages.business_connection_id=excluded.business_connection_id
        """, chat, mid, cid, sender, name, direction, media, text, date, edited)
        return old


async def delete_business(chat, cid, ids, when):
    return await _get_pool().fetch("""
        WITH removed AS (
            UPDATE business_messages SET deleted_at=$4
            WHERE chat_id=$1 AND business_connection_id=$2 AND message_id=ANY($3::bigint[])
            RETURNING *
        )
        SELECT message_id, sender_name, direction, created_at, media_type, text
        FROM unnest($3::bigint[]) AS ids(message_id) LEFT JOIN removed USING(message_id)
        ORDER BY created_at NULLS LAST, message_id
    """, chat, cid, ids, when)


async def business_batch(chat, cid, first, last):
    return await _get_pool().fetch("""
        SELECT message_id,sender_name,text FROM business_messages
        WHERE chat_id=$1 AND business_connection_id=$2 AND message_id BETWEEN $3 AND $4
          AND deleted_at IS NULL AND direction='in' AND text <> ''
        ORDER BY message_id DESC LIMIT 50
    """, chat, cid, first, last)


async def save_triage(chat, cid, mid, name, tasks, drafts):
    async with _get_pool().acquire() as conn, conn.transaction():
        for body, due in tasks:
            await conn.execute("""
                INSERT INTO business_tasks(chat_id,sender_name,text,due_hint,source_message_id)
                VALUES ($1,$2,$3,$4,$5)
            """, chat, name, body, due, mid)
        return [await conn.fetchval("""
            INSERT INTO business_drafts(chat_id,business_connection_id,reply_to_message_id,draft_text)
            VALUES ($1,$2,$3,$4) RETURNING id
        """, chat, cid, mid, draft) for draft in drafts]


async def pending_draft(draft_id):
    return await _get_pool().fetchrow(
        "SELECT * FROM business_drafts WHERE id=$1 AND status='pending'", draft_id
    )


async def close_drafts(row):
    # Фиксируем закрытие всей группы ДО вызова Telegram, включая случай сетевого таймаута.
    ids = await _get_pool().fetch("""
        UPDATE business_drafts SET status='dismissed'
        WHERE chat_id=$1 AND business_connection_id=$2 AND reply_to_message_id=$3
          AND status='pending' RETURNING id
    """, row["chat_id"], row["business_connection_id"], row["reply_to_message_id"])
    return any(item["id"] == row["id"] for item in ids)


async def mark_sent(draft_id):
    await _get_pool().execute("UPDATE business_drafts SET status='sent' WHERE id=$1", draft_id)


async def active_tasks(limit):
    from bot.config import BUSINESS_IGNORE_CHAT_IDS
    return await _get_pool().fetch("""
        SELECT * FROM business_tasks WHERE status='active' AND chat_id <> ALL($1::bigint[])
        ORDER BY id LIMIT $2
    """, list(BUSINESS_IGNORE_CHAT_IDS), limit)


async def complete_task(task_id):
    from bot.config import BUSINESS_IGNORE_CHAT_IDS
    await _get_pool().execute("""
        UPDATE business_tasks SET status='done' WHERE id=$1 AND chat_id <> ALL($2::bigint[])
    """, task_id, list(BUSINESS_IGNORE_CHAT_IDS))


async def cleanup_business():
    from bot.config import BUSINESS_RETENTION_DAYS
    async with _get_pool().acquire() as conn, conn.transaction():
        for table in ("business_messages", "business_drafts"):
            await conn.execute(
                f"DELETE FROM {table} WHERE created_at < now() - make_interval(days => $1)",
                BUSINESS_RETENTION_DAYS,
            )
