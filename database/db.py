
import logging
import uuid

from datetime import datetime, timezone
from pathlib import Path

import aiosqlite


# ==========================================
# НАСТРОЙКИ БАЗЫ ДАННЫХ
# ==========================================

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "bot.db"


# ==========================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ==========================================

def get_current_time() -> str:
    """Возвращает текущее время в формате UTC."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ==========================================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ ДАННЫХ
# ==========================================

async def init_db() -> None:
    """
    Создаёт необходимые таблицы NordKey.

    Существующие данные пользователей сохраняются.
    """

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:

        # Таблица пользователей.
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

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_telegram_id
            ON users (telegram_id)
        """)

        # Заявки на пополнение баланса.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                deposit_id TEXT NOT NULL UNIQUE,

                telegram_id INTEGER NOT NULL,

                amount INTEGER NOT NULL
                    CHECK (amount > 0),

                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'paid', 'cancelled')),

                provider_payment_id TEXT UNIQUE,

                created_at TEXT NOT NULL,

                paid_at TEXT,

                FOREIGN KEY (telegram_id)
                    REFERENCES users (telegram_id)
            )
        """)

        # История финансовых операций.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                telegram_id INTEGER NOT NULL,

                transaction_type TEXT NOT NULL,

                amount INTEGER NOT NULL
                    CHECK (amount > 0),

                description TEXT,

                deposit_id TEXT UNIQUE,

                provider_payment_id TEXT UNIQUE,

                created_at TEXT NOT NULL,

                FOREIGN KEY (telegram_id)
                    REFERENCES users (telegram_id)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_transactions_user
            ON transactions (telegram_id, created_at)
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
    Регистрирует пользователя или обновляет его данные.

    Возвращает True, если пользователь новый.
    """

    current_time = get_current_time()

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute(
            "SELECT id FROM users WHERE telegram_id = ?",
            (telegram_id,)
        )

        existing_user = await cursor.fetchone()

        if existing_user is None:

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

            logger.info("Зарегистрирован пользователь: %s", telegram_id)

            return True

        await db.execute("""
            UPDATE users
            SET username = ?,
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
    """Возвращает данные пользователя."""

    async with aiosqlite.connect(DB_PATH) as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT *
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,))

        user = await cursor.fetchone()

        return dict(user) if user else None


# ==========================================
# ПОЛУЧЕНИЕ БАЛАНСА
# ==========================================

async def get_balance(telegram_id: int) -> int | None:
    """
    Возвращает баланс пользователя в копейках.

    None означает, что пользователь не найден.
    """

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            SELECT balance
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,))

        result = await cursor.fetchone()

        return result[0] if result else None


# ==========================================
# СОЗДАНИЕ ЗАЯВКИ НА ПОПОЛНЕНИЕ
# ==========================================

async def create_deposit(
    telegram_id: int,
    amount: int
) -> str:
    """
    Создаёт заявку на пополнение баланса.

    amount — сумма в копейках.

    Например:
        10000 = 100 рублей.

    Возвращает уникальный ID заявки.
    """

    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise ValueError("Сумма пополнения должна быть положительным целым числом копеек.")

    deposit_id = uuid.uuid4().hex
    current_time = get_current_time()

    async with aiosqlite.connect(DB_PATH) as db:

        cursor = await db.execute("""
            INSERT INTO deposits (
                deposit_id,
                telegram_id,
                amount,
                status,
                created_at
            )
            VALUES (?, ?, ?, 'pending', ?)
        """, (
            deposit_id,
            telegram_id,
            amount,
            current_time
        ))

        await db.commit()

        logger.info(
            "Создана заявка на пополнение: %s, сумма: %s коп.",
            deposit_id,
            amount
        )

    return deposit_id


# ==========================================
# ПОДТВЕРЖДЕНИЕ ПОПОЛНЕНИЯ
# ==========================================

async def confirm_deposit(
    deposit_id: str,
    provider_payment_id: str
) -> bool:
    """
    Подтверждает оплату и зачисляет деньги пользователю.

    ВАЖНО:
    Вызывать эту функцию можно только после проверки
    подлинного уведомления от платёжного провайдера.

    Возвращает:
        True  — деньги успешно зачислены.
        False — заявка уже была оплачена.
    """

    if not deposit_id or not provider_payment_id:
        raise ValueError("Не указан ID заявки или платежа.")

    async with aiosqlite.connect(DB_PATH) as db:

        try:
            # Блокируем конкурирующие операции записи.
            await db.execute("BEGIN IMMEDIATE")

            cursor = await db.execute("""
                SELECT telegram_id, amount, status
                FROM deposits
                WHERE deposit_id = ?
            """, (deposit_id,))

            deposit = await cursor.fetchone()

            if deposit is None:
                raise ValueError("Заявка на пополнение не найдена.")

            telegram_id, amount, status = deposit

            # Защита от повторного зачисления.
            if status == "paid":
                await db.rollback()
                return False

            if status != "pending":
                raise ValueError("Заявка не ожидает оплаты.")

            current_time = get_current_time()

            # Зачисляем средства на баланс.
            cursor = await db.execute("""
                UPDATE users
                SET balance = balance + ?,
                    updated_at = ?
                WHERE telegram_id = ?
            """, (
                amount,
                current_time,
                telegram_id
            ))

            if cursor.rowcount != 1:
                raise ValueError("Пользователь не найден.")

            # Записываем операцию в историю.
            await db.execute("""
                INSERT INTO transactions (
                    telegram_id,
                    transaction_type,
                    amount,
                    description,
                    deposit_id,
                    provider_payment_id,
                    created_at
                )
                VALUES (?, 'deposit', ?, ?, ?, ?, ?)
            """, (
                telegram_id,
                amount,
                "Пополнение баланса",
                deposit_id,
                provider_payment_id,
                current_time
            ))

            # Отмечаем заявку как оплаченную.
            await db.execute("""
                UPDATE deposits
                SET status = 'paid',
                    provider_payment_id = ?,
                    paid_at = ?
                WHERE deposit_id = ?
            """, (
                provider_payment_id,
                current_time,
                deposit_id
            ))

            # Все изменения фиксируются одной транзакцией.
            await db.commit()

            logger.info(
                "Баланс пополнен: user=%s, amount=%s коп.",
                telegram_id,
                amount
            )

            return True

        except Exception:
            # При любой ошибке отменяем все изменения.
            await db.rollback()
            raise


# ==========================================
# ИСТОРИЯ ОПЕРАЦИЙ
# ==========================================

async def get_transactions(
    telegram_id: int,
    limit: int = 10
) -> list[dict]:
    """
    Возвращает последние финансовые операции пользователя.
    """

    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("Лимит должен быть положительным целым числом.")

    async with aiosqlite.connect(DB_PATH) as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT
                transaction_type,
                amount,
                description,
                created_at
            FROM transactions
            WHERE telegram_id = ?
            ORDER BY id DESC
            LIMIT ?
        """, (
            telegram_id,
            limit
        ))

        transactions = await cursor.fetchall()

        return [dict(row) for row in transactions]
