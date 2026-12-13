
import logging

from datetime import datetime, timezone
from pathlib import Path

import aiosqlite


# ==========================================
# НАСТРОЙКИ БАЗЫ ДАННЫХ
# ==========================================

logger = logging.getLogger(__name__)

# Определяем путь к базе данных.
# База будет находиться в папке data.
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "bot.db"


# ==========================================
# ПОЛУЧЕНИЕ ТЕКУЩЕГО ВРЕМЕНИ
# ==========================================

def get_current_time() -> str:
    """
    Возвращает текущее время в формате ISO 8601 (UTC).
    """

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ==========================================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ ДАННЫХ
# ==========================================

async def init_db() -> None:
    """
    Создаёт базу данных и таблицу пользователей,
    если они ещё не существуют.
    """

    # Создаём папку data, если её ещё нет.
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:

        # Создаём таблицу пользователей.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                telegram_id INTEGER NOT NULL UNIQUE,

                username TEXT,

                first_name TEXT,

                balance INTEGER NOT NULL DEFAULT 0,

                created_at TEXT NOT NULL,

                updated_at TEXT NOT NULL
            )
        """)

        # Индекс для быстрого поиска пользователей.
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_telegram_id
            ON users (telegram_id)
        """)

        await db.commit()

    logger.info("База данных NordKey успешно инициализирована.")


# ==========================================
# РЕГИСТРАЦИЯ ПОЛЬЗОВАТЕЛЯ
# ==========================================

async def register_user(
    telegram_id: int,
    username: str | None,
    first_name: str | None
) -> bool:
    """
    Регистрирует нового пользователя.

    Если пользователь уже существует,
    обновляет его имя и username.

    Возвращает:
        True  — пользователь зарегистрирован впервые.
        False — пользователь уже существовал.
    """

    current_time = get_current_time()

    async with aiosqlite.connect(DB_PATH) as db:

        # Проверяем, существует ли пользователь.
        cursor = await db.execute(
            "SELECT id FROM users WHERE telegram_id = ?",
            (telegram_id,)
        )

        existing_user = await cursor.fetchone()

        if existing_user is None:

            # Добавляем нового пользователя.
            await db.execute("""
                INSERT INTO users (
                    telegram_id,
                    username,
                    first_name,
                    balance,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, 0, ?, ?)
            """, (
                telegram_id,
                username,
                first_name,
                current_time,
                current_time
            ))

            await db.commit()

            logger.info(
                "Новый пользователь зарегистрирован: %s",
                telegram_id
            )

            return True

        else:

            # Обновляем информацию существующего пользователя.
            # Баланс и дата регистрации остаются неизменными.
            await db.execute("""
                UPDATE users
                SET
                    username = ?,
                    first_name = ?,
                    updated_at = ?
                WHERE telegram_id = ?
            """, (
                username,
                first_name,
                current_time,
                telegram_id
            ))

            await db.commit()

            return False


# ==========================================
# ПОЛУЧЕНИЕ ПОЛЬЗОВАТЕЛЯ
# ==========================================

async def get_user(telegram_id: int) -> dict | None:
    """
    Получает информацию о пользователе по Telegram ID.

    Возвращает словарь с данными пользователя
    или None, если пользователь не найден.
    """

    async with aiosqlite.connect(DB_PATH) as db:

        # Включаем получение результатов в виде словарей.
        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT *
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,))

        user = await cursor.fetchone()

        if user is None:
            return None

        return dict(user)
