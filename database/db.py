
import logging
import os
import json
import re
import uuid

from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import aiosqlite


# ==========================================
# НАСТРОЙКИ БАЗЫ ДАННЫХ
# ==========================================

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "bot.db"

# Один месяц подписки — ровно 30 дней.
SUBSCRIPTION_DURATION_DAYS = 30

# Лимит START — 10 ГБ.
# Используем двоичные гигабайты: 10 * 1024^3 байт.
START_TRAFFIC_LIMIT = 10 * 1024 ** 3
PAID_TARIFF_CODES = frozenset({"STANDARD", "PREMIUM"})
PURCHASE_CONFIRM_MINUTES = 10


class StartAlreadyUsedError(ValueError):
    """Бесплатный тариф START уже был активирован."""

    def __init__(self) -> None:
        super().__init__("Бесплатный тариф START можно активировать только один раз.")


MAINTENANCE_MESSAGE = "Идут технические работы. Новые покупки, продления и промокоды временно недоступны."


class MaintenanceError(ValueError):
    def __init__(self):
        super().__init__(MAINTENANCE_MESSAGE)


# Only structured values: no messages, VPN links, credentials, promo codes,
# broadcast bodies or financial notes. State-changing callers use their transaction.
AUDIT_ACTIONS = frozenset({
    "test_credit", "test_debit", "extend", "revoke", "maintenance_on", "maintenance_off",
    "promo_create", "promo_disable", "server_on", "server_off",
    "broadcast_draft", "broadcast_queue", "finance_income", "finance_expense", "finance_void",
    "sync_ok", "sync_failed", "backup_ok", "backup_failed", "restore_check_ok", "restore_check_failed",
    "emoji_set", "emoji_reset", "banner_set", "banner_reset",
    "export_ok", "export_failed", "export_check_ok", "export_check_failed", "offsite_confirm", "vpn_confirm"
})


async def write_admin_audit(conn, owner_id, action, target="", value=None):
    if (action not in AUDIT_ACTIONS or type(owner_id) is not int or owner_id <= 0
            or not re.fullmatch(r"[a-zA-Z0-9_-]{0,40}", target)
            or (value is not None and type(value) is not int)):
        raise ValueError("Недопустимая запись журнала.")
    await conn.execute("""
        INSERT INTO admin_audit(owner_id,action,target,value,created_at)
        VALUES(?,?,?,?,?)
    """, (owner_id,action,target,value,get_current_time()))


async def record_admin_audit(owner_id, action, target="", value=None):
    async with db_connection() as conn:
        await write_admin_audit(conn,owner_id,action,target,value)
        await conn.commit()


async def maintenance_enabled(conn=None) -> bool:
    if conn is None:
        async with db_connection() as connection:
            return await maintenance_enabled(connection)
    cur = await conn.execute("SELECT enabled FROM service_maintenance WHERE id=1")
    return bool((await cur.fetchone())[0])


async def set_maintenance(owner_id: int, enabled: bool) -> bool:
    async with db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        changed = await maintenance_enabled(conn) != enabled
        if changed:
            await conn.execute("UPDATE service_maintenance SET enabled=?, changed_at=?, owner_id=? WHERE id=1",
                               (int(enabled), get_current_time(), owner_id))
            if enabled:
                await conn.execute("UPDATE purchase_intents SET state='cancelled' WHERE state='pending'")
            await write_admin_audit(conn, owner_id, "maintenance_on" if enabled else "maintenance_off")
        await conn.commit()
        return changed


class PurchaseConfirmationError(ValueError):
    """Missing, expired, cancelled or stale confirmation. No charge."""


class PurchaseAlreadyConfirmedError(PurchaseConfirmationError):
    """This exact confirmation has already committed successfully."""


# ==========================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ==========================================

def get_current_time() -> str:
    """Возвращает текущее время UTC в ISO-формате."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_datetime_after_days(days: int, start_time: str | None = None) -> str:
    """
    Возвращает дату через указанное количество дней.

    Если start_time передан, отсчёт ведётся от него.
    Иначе используется текущее время.
    """

    if start_time:
        start_date = datetime.fromisoformat(start_time)
    else:
        start_date = datetime.now(timezone.utc)

    return (
        start_date + timedelta(days=days)
    ).isoformat(timespec="seconds")


def validate_positive_integer(value: int, field_name: str) -> None:
    """Проверяет, что значение является положительным целым числом."""

    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field_name} должно быть положительным целым числом.")


@asynccontextmanager
async def db_connection():
    """
    Открывает соединение с SQLite.

    Включаем проверку внешних ключей для каждого соединения.
    """

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        yield db


# ==========================================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ ДАННЫХ
# ==========================================

async def init_db() -> None:
    """
    Создаёт таблицы NordKey.

    Существующие данные пользователей, балансов,
    пополнений и операций сохраняются.
    """

    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Existing hosts/files are not moved. Private permissions are best effort:
    # some managed volumes enforce their own mode and must not prevent startup.
    try:
        DATA_DIR.chmod(0o700)
        if DB_PATH.exists():
            DB_PATH.chmod(0o600)
    except OSError:
        logger.warning("Не удалось ограничить права папки/файла базы; проверь хостинг.")

    async with db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                value INTEGER,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_time ON admin_audit(created_at)")

        # ----------------------------------
        # ПОЛЬЗОВАТЕЛИ
        # ----------------------------------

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

        # Язык интерфейса — отдельная настройка, не меняет финансовые данные.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
                language TEXT NOT NULL DEFAULT 'ru' CHECK(language IN ('ru','en'))
            )
        """)

        # Непрозрачный токен ссылки не раскрывает Telegram ID владельца.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_links (
                telegram_id INTEGER PRIMARY KEY,
                token TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                FOREIGN KEY (telegram_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_invites (
                invited_id INTEGER PRIMARY KEY,
                inviter_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                qualified_at TEXT,
                awarded_at TEXT,
                reward_days INTEGER NOT NULL DEFAULT 0 CHECK(reward_days >= 0),
                CHECK(invited_id != inviter_id),
                FOREIGN KEY (invited_id) REFERENCES users(telegram_id),
                FOREIGN KEY (inviter_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_referral_inviter ON referral_invites(inviter_id)
        """)

        # Outbox: уведомление фиксируется в той же транзакции, что и событие.
        # Создание триггеров не рассылает уведомления о старых регистрациях.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_notices (
                invited_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('registered', 'rewarded')),
                days INTEGER NOT NULL DEFAULT 0 CHECK(days >= 0),
                created_at TEXT NOT NULL,
                next_attempt_at TEXT NOT NULL,
                processed_at TEXT,
                PRIMARY KEY(invited_id, kind),
                FOREIGN KEY(invited_id) REFERENCES referral_invites(invited_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_referral_notices_pending
            ON referral_notices(processed_at, next_attempt_at)
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS notify_referral_registration
            AFTER INSERT ON referral_invites
            BEGIN
                INSERT OR IGNORE INTO referral_notices(invited_id,kind,days,created_at,next_attempt_at)
                VALUES (NEW.invited_id,'registered',0,NEW.created_at,NEW.created_at);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS notify_referral_reward
            AFTER UPDATE OF qualified_at, awarded_at, reward_days ON referral_invites
            WHEN NEW.qualified_at IS NOT NULL AND NEW.awarded_at IS NOT NULL AND NEW.reward_days > 0
            BEGIN
                INSERT OR IGNORE INTO referral_notices(invited_id,kind,days,created_at,next_attempt_at)
                VALUES (NEW.invited_id,'rewarded',NEW.reward_days,NEW.awarded_at,NEW.awarded_at);
            END
        """)

        # ----------------------------------
        # ЗАЯВКИ НА ПОПОЛНЕНИЕ
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deposit_id TEXT NOT NULL UNIQUE,
                telegram_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'paid', 'cancelled')),
                provider_payment_id TEXT UNIQUE,
                created_at TEXT NOT NULL,
                paid_at TEXT,
                FOREIGN KEY (telegram_id)
                    REFERENCES users (telegram_id)
            )
        """)

        # ----------------------------------
        # ИСТОРИЯ ФИНАНСОВЫХ ОПЕРАЦИЙ
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                transaction_type TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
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

        # ----------------------------------
        # ТАРИФЫ NORDKEY
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tariffs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                code TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,

                price INTEGER NOT NULL DEFAULT 0
                    CHECK (price >= 0),

                duration_days INTEGER NOT NULL
                    CHECK (duration_days > 0),

                device_limit INTEGER NOT NULL
                    CHECK (device_limit > 0),

                traffic_limit_bytes INTEGER,

                server_access TEXT NOT NULL
                    CHECK (
                        server_access IN (
                            'basic',
                            'extended',
                            'all'
                        )
                    ),

                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1)),

                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        # ----------------------------------
        # ПОДПИСКИ ПОЛЬЗОВАТЕЛЕЙ
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                telegram_id INTEGER NOT NULL,

                tariff_code TEXT NOT NULL,

                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (
                        status IN (
                            'active',
                            'expired',
                            'cancelled'
                        )
                    ),

                started_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,

                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,

                FOREIGN KEY (telegram_id)
                    REFERENCES users (telegram_id),

                FOREIGN KEY (tariff_code)
                    REFERENCES tariffs (code)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_subscriptions_user
            ON subscriptions (telegram_id, status)
        """)

        # У пользователя может быть только одна активная подписка.
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_subscription
            ON subscriptions (telegram_id)
            WHERE status = 'active'
        """)

        # Одноразовые подтверждения покупок. Состояние и финансовая операция
        # фиксируются одной транзакцией; повторный callback не списывает деньги.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS purchase_intents (
                token TEXT PRIMARY KEY,
                telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                tariff_code TEXT NOT NULL REFERENCES tariffs(code),
                quote_json TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','completed','cancelled')),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                completed_at TEXT,
                subscription_id INTEGER,
                result_expires_at TEXT
            )
        """)
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_purchase_one_pending
            ON purchase_intents(telegram_id) WHERE state='pending'
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_purchase_expiry
            ON purchase_intents(state, expires_at)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS service_maintenance (
                id INTEGER PRIMARY KEY CHECK(id=1),
                enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                changed_at TEXT, owner_id INTEGER
            )
        """)
        await db.execute("INSERT OR IGNORE INTO service_maintenance(id,enabled) VALUES(1,0)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS monitor_state (
                server_id TEXT PRIMARY KEY,
                status TEXT NOT NULL CHECK(status IN ('unknown','up','down')),
                good INTEGER NOT NULL, bad INTEGER NOT NULL,
                checked_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS monitor_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('up','down')),
                created_at TEXT NOT NULL, delivered_at TEXT
            )
        """)
        # Пожизненная история активации START по telegram_id.
        # Без внешнего ключа: удаление профиля не должно возвращать пробный тариф.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS start_activations (
                telegram_id INTEGER PRIMARY KEY,
                activated_at TEXT NOT NULL
            )
        """)

        # Миграция старой БД: учитываем START в любом статусе.
        # Повторный запуск безопасен, ранее сохранённая отметка не меняется.
        await db.execute("""
            INSERT OR IGNORE INTO start_activations (telegram_id, activated_at)
            SELECT telegram_id, MIN(started_at)
            FROM subscriptions
            WHERE tariff_code = 'START'
            GROUP BY telegram_id
        """)

        # ----------------------------------
        # 30-ДНЕВНЫЕ ПЕРИОДЫ ПОДПИСКИ
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscription_periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                subscription_id INTEGER NOT NULL,

                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL,

                traffic_limit_bytes INTEGER,

                traffic_used_bytes INTEGER NOT NULL DEFAULT 0
                    CHECK (traffic_used_bytes >= 0),

                created_at TEXT NOT NULL,

                FOREIGN KEY (subscription_id)
                    REFERENCES subscriptions (id)
                    ON DELETE CASCADE,

                UNIQUE (subscription_id, starts_at)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_subscription_periods
            ON subscription_periods (subscription_id, starts_at)
        """)

        # ----------------------------------
        # УСТРОЙСТВА ПОЛЬЗОВАТЕЛЕЙ
        # ----------------------------------

        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscription_devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                subscription_id INTEGER NOT NULL,

                device_key TEXT NOT NULL,

                external_client_id TEXT,

                label TEXT,

                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1)),

                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,

                FOREIGN KEY (subscription_id)
                    REFERENCES subscriptions (id)
                    ON DELETE CASCADE,

                UNIQUE (subscription_id, device_key)
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_subscription_devices
            ON subscription_devices (subscription_id, is_active)
        """)

        # ----------------------------------
        # УЧЁТ ТРАФИКА
        # ----------------------------------

        # Каждая запись — отдельное обновление статистики.
        # source_event_id защищает от повторного учёта
        # одного и того же события от внешней системы.

        await db.execute("""
            CREATE TABLE IF NOT EXISTS traffic_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                subscription_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL,

                upload_bytes INTEGER NOT NULL DEFAULT 0
                    CHECK (upload_bytes >= 0),

                download_bytes INTEGER NOT NULL DEFAULT 0
                    CHECK (download_bytes >= 0),

                source_event_id TEXT UNIQUE,

                recorded_at TEXT NOT NULL,

                FOREIGN KEY (subscription_id)
                    REFERENCES subscriptions (id)
                    ON DELETE CASCADE,

                FOREIGN KEY (period_id)
                    REFERENCES subscription_periods (id)
                    ON DELETE CASCADE
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_traffic_period
            ON traffic_usage (period_id, recorded_at)
        """)

        # Состояние удалённых клиентов 3X-UI.
        # UUID и email сохраняются до первого обращения к API, чтобы повтор
        # после ошибки сети не создавал дубликаты.
        # ID inbound уникален только внутри одной панели. Сохраняем UUID
        # и историю прежней панели как primary, миграция в общей транзакции.
        cols = await db.execute("PRAGMA table_info(vpn_clients)")
        names = {row[1] for row in await cols.fetchall()}
        legacy = bool(names) and "server_id" not in names
        if legacy:
            await db.execute("ALTER TABLE vpn_clients RENAME TO vpn_clients_v20")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS vpn_clients (
                telegram_id INTEGER NOT NULL,
                server_id TEXT NOT NULL DEFAULT 'primary',
                inbound_id INTEGER NOT NULL CHECK (inbound_id > 0),
                client_id TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                synced_expires_at TEXT,
                synced_tariff_code TEXT,
                traffic_used_bytes INTEGER,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (telegram_id, server_id, inbound_id),
                FOREIGN KEY (telegram_id) REFERENCES users (telegram_id)
            )
        """)
        if legacy:
            await db.execute("""
                INSERT INTO vpn_clients (telegram_id, server_id, inbound_id, client_id, email,
                    enabled, synced_expires_at, synced_tariff_code, traffic_used_bytes, updated_at)
                SELECT telegram_id, 'primary', inbound_id, client_id, email, enabled,
                    synced_expires_at, synced_tariff_code, traffic_used_bytes, updated_at
                FROM vpn_clients_v20
            """)
            await db.execute("DROP TABLE vpn_clients_v20")
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_vpn_clients_enabled
            ON vpn_clients (telegram_id, enabled)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS vpn_server_preferences (
                telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
                server_id TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS vpn_server_settings (
                server_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1))
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS vpn_server_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
                server_id TEXT NOT NULL, enabled INTEGER NOT NULL, created_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admin_test_credits (
                action_id TEXT PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                telegram_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                created_at TEXT NOT NULL,
                FOREIGN KEY (telegram_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                tariff_code TEXT NOT NULL CHECK(tariff_code IN ('STANDARD','PREMIUM')),
                days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 365),
                max_uses INTEGER NOT NULL CHECK(max_uses BETWEEN 1 AND 10000),
                enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
                created_at TEXT NOT NULL,
                FOREIGN KEY (tariff_code) REFERENCES tariffs(code)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_redemptions (
                code TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                subscription_id INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL,
                PRIMARY KEY (code, telegram_id),
                FOREIGN KEY (code) REFERENCES promo_codes(code),
                FOREIGN KEY (telegram_id) REFERENCES users(telegram_id),
                FOREIGN KEY (subscription_id) REFERENCES subscriptions(id)
            )
        """)

        # История сервисных уведомлений: продление создаёт новый ключ expiry.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS subscription_notices (
                subscription_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                stage TEXT NOT NULL CHECK (stage IN ('3d', '1d', 'expired')),
                sent_at TEXT NOT NULL,
                PRIMARY KEY (subscription_id, expires_at, stage),
                FOREIGN KEY (subscription_id) REFERENCES subscriptions(id) ON DELETE CASCADE
            )
        """)

        # ----------------------------------
        # ДОБАВЛЕНИЕ СТАРТОВЫХ ТАРИФОВ
        # ----------------------------------

        current_time = get_current_time()

        tariffs = [
            (
                "START",
                "START",
                0,
                30,
                1,
                START_TRAFFIC_LIMIT,
                "basic",
                current_time,
                current_time,
            ),
            (
                "STANDARD",
                "STANDARD",
                30000,
                30,
                3,
                None,
                "extended",
                current_time,
                current_time,
            ),
            (
                "PREMIUM",
                "PREMIUM",
                150000,
                30,
                5,
                None,
                "all",
                current_time,
                current_time,
            ),
        ]

        # INSERT OR IGNORE сохраняет изменения тарифов,
        # если они будут сделаны позднее через админ-панель.
        await db.executemany("""
            INSERT OR IGNORE INTO tariffs (
                code,
                name,
                price,
                duration_days,
                device_limit,
                traffic_limit_bytes,
                server_access,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, tariffs)

        await db.commit()

    from services.operations import init_operations
    await init_operations()
    from services.finance import init_finance
    await init_finance()
    from services.visual import init_visual
    await init_visual()
    try:
        DB_PATH.chmod(0o600)
    except OSError:
        logger.warning("Права файла базы не удалось ограничить; проверь хостинг.")
    logger.info("База данных NordKey успешно инициализирована.")


# ==========================================
# РЕГИСТРАЦИЯ ПОЛЬЗОВАТЕЛЯ
# ==========================================

async def register_user(
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    referral_token: str | None = None,
) -> bool:
    """Привязка приглашения только при первой регистрации, атомарно."""

    current_time = get_current_time()

    async with db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")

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

            if referral_token and re.fullmatch(r"[a-f0-9]{32}", referral_token):
                # Существующего пользователя никогда не перепривязываем.
                await db.execute("""
                    INSERT INTO referral_invites (invited_id, inviter_id, created_at)
                    SELECT ?, telegram_id, ? FROM referral_links
                    WHERE token=? AND telegram_id != ?
                    ON CONFLICT(invited_id) DO NOTHING
                """, (telegram_id, current_time, referral_token, telegram_id))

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

    async with db_connection() as db:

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
    """Возвращает баланс пользователя в копейках."""

    async with db_connection() as db:

        cursor = await db.execute("""
            SELECT balance
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,))

        result = await cursor.fetchone()

        return result[0] if result else None


# ==========================================
# ПОЛУЧЕНИЕ ТАРИФОВ
# ==========================================

async def get_tariffs(active_only: bool = True) -> list[dict]:
    """Возвращает список тарифов NordKey."""

    async with db_connection() as db:

        db.row_factory = aiosqlite.Row

        if active_only:
            query = """
                SELECT *
                FROM tariffs
                WHERE is_active = 1
                ORDER BY price ASC
            """
            cursor = await db.execute(query)

        else:
            cursor = await db.execute("""
                SELECT *
                FROM tariffs
                ORDER BY price ASC
            """)

        rows = await cursor.fetchall()

        return [dict(row) for row in rows]


async def get_tariff(tariff_code: str) -> dict | None:
    """Возвращает один тариф по его коду."""

    async with db_connection() as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT *
            FROM tariffs
            WHERE code = ?
        """, (tariff_code.upper(),))

        tariff = await cursor.fetchone()

        return dict(tariff) if tariff else None


# ==========================================
# ПОЛУЧЕНИЕ АКТИВНОЙ ПОДПИСКИ
# ==========================================

async def get_active_subscription(
    telegram_id: int
) -> dict | None:
    """Возвращает активную подписку и её текущий период."""

    current_time = get_current_time()

    async with db_connection() as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT
                s.id AS subscription_id,
                s.telegram_id,
                s.tariff_code,
                s.status,
                s.started_at,
                s.expires_at,

                t.name AS tariff_name,
                t.price,
                t.duration_days,
                t.device_limit,
                t.traffic_limit_bytes,
                t.server_access,

                p.id AS period_id,
                p.starts_at AS period_starts_at,
                p.ends_at AS period_ends_at,
                p.traffic_limit_bytes AS period_traffic_limit,
                p.traffic_used_bytes

            FROM subscriptions s

            JOIN tariffs t
                ON t.code = s.tariff_code

            LEFT JOIN subscription_periods p
                ON p.subscription_id = s.id
                AND p.starts_at <= ?
                AND p.ends_at > ?

            WHERE s.telegram_id = ?
                AND s.status = 'active'
                AND s.expires_at > ?

            ORDER BY p.starts_at DESC
            LIMIT 1
        """, (
            current_time,
            current_time,
            telegram_id,
            current_time
        ))

        subscription = await cursor.fetchone()

        return dict(subscription) if subscription else None


# ==========================================
# ПОКУПКА И ПРОДЛЕНИЕ ТАРИФА
# ==========================================

async def has_used_start(telegram_id: int) -> bool:
    """Проверка для интерфейса; окончательное решение принимает purchase_tariff."""
    async with db_connection() as db:
        cursor = await db.execute("""
            SELECT 1 FROM start_activations WHERE telegram_id = ?
        """, (telegram_id,))
        return await cursor.fetchone() is not None


async def _purchase_quote(conn, telegram_id: int, tariff_code: str, now: str) -> dict:
    """Price/terms + current active subscription, evaluated under the write lock."""
    cur = await conn.execute("""
        SELECT code,name,price,duration_days,device_limit,traffic_limit_bytes,server_access
        FROM tariffs WHERE code=? AND is_active=1
    """, (tariff_code,))
    row = await cur.fetchone()
    if not row:
        raise ValueError("Тариф не найден или отключён.")
    tariff = dict(zip(("code","name","price","duration_days","device_limit",
                      "traffic_limit_bytes","server_access"), row))
    cur = await conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,))
    if not await cur.fetchone():
        raise ValueError("Пользователь не найден.")
    if tariff_code == "START":
        cur = await conn.execute("SELECT 1 FROM start_activations WHERE telegram_id=?", (telegram_id,))
        if await cur.fetchone():
            raise StartAlreadyUsedError()
    cur = await conn.execute("""
        SELECT id,tariff_code,expires_at FROM subscriptions
        WHERE telegram_id=? AND status='active' AND expires_at>?
    """, (telegram_id, now))
    active = await cur.fetchone()
    if active and active[1] != tariff_code and not (
        active[1] == "START" and tariff_code in PAID_TARIFF_CODES
    ):
        raise ValueError("У тебя уже действует другой тариф. Смена тарифа пока не поддерживается.")
    return {"tariff": tariff, "active": list(active) if active else None}


def _encode_quote(quote: dict) -> str:
    return json.dumps(quote, sort_keys=True, ensure_ascii=False, separators=(",",":"))


async def create_purchase_intent(telegram_id: int, tariff_code: str) -> dict:
    """Only one pending confirmation per user. Repeated selection reuses it
    for the same unchanged offer; selecting another offer invalidates it.
    """
    tariff_code = tariff_code.upper()
    async with db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if await maintenance_enabled(conn):
            raise MaintenanceError()
        now = get_current_time()
        quote = await _purchase_quote(conn, telegram_id, tariff_code, now)
        encoded = _encode_quote(quote)
        cur = await conn.execute("""
            SELECT token,quote_json,expires_at FROM purchase_intents
            WHERE telegram_id=? AND state='pending'
        """, (telegram_id,))
        prior = await cur.fetchone()
        if prior and prior[1] == encoded and prior[2] > now:
            await conn.commit()
            return {"token": prior[0], "expires_at": prior[2], **quote}
        # Expired/cancelled confirmations have no financial effect. Keep
        # completed receipts permanently; clean up old unused offers.
        await conn.execute("""
            DELETE FROM purchase_intents
            WHERE state IN ('pending','cancelled') AND expires_at<=?
        """, (now,))
        await conn.execute("""
            UPDATE purchase_intents SET state='cancelled'
            WHERE telegram_id=? AND state='pending'
        """, (telegram_id,))
        token = uuid.uuid4().hex
        expires = (datetime.fromisoformat(now)+timedelta(minutes=PURCHASE_CONFIRM_MINUTES)).isoformat(timespec="seconds")
        await conn.execute("""
            INSERT INTO purchase_intents(token,telegram_id,tariff_code,quote_json,state,created_at,expires_at)
            VALUES(?,?,?,?,'pending',?,?)
        """, (token,telegram_id,tariff_code,encoded,now,expires))
        await conn.commit()
        return {"token":token,"expires_at":expires,**quote}


async def cancel_purchase_intent(telegram_id: int, token: str) -> bool:
    async with db_connection() as conn:
        cur = await conn.execute("""
            UPDATE purchase_intents SET state='cancelled'
            WHERE token=? AND telegram_id=? AND state='pending'
        """, (token,telegram_id))
        await conn.commit()
        return cur.rowcount == 1


async def confirm_purchase(telegram_id: int, token: str) -> dict:
    """Public callback entry point, always requires an owned one-time token."""
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise PurchaseConfirmationError("Подтверждение устарело. Открой тариф заново.")
    return await purchase_tariff(telegram_id, intent_token=token)


async def purchase_tariff(
    telegram_id: int,
    tariff_code: str | None = None,
    *,
    intent_token: str | None = None,
) -> dict:
    """
    Покупает тариф за внутренний баланс.
    В Telegram требуется confirm_purchase с одноразовым intent_token;
    прямой вызов с tariff_code оставлен внутренним операциям/тестам.

    START доступен только один раз за всё время по telegram_id.
    При переходе с START на платный тариф старая подписка отменяется,
    новый платный период начинается с момента покупки.
    При продлении того же платного тарифа дни добавляются
    к окончанию текущей подписки. Смена между платными тарифами
    пока не поддерживается.

    Если активной подписки нет, создаётся новая на 30 дней.

    Списание денег, создание подписки и запись операции
    происходят в одной SQLite-транзакции.

    ВНИМАНИЕ:
    Функция не выдаёт реальный VLESS-ключ.
    Для этого позже будет подключена 3X-UI.
    """

    if intent_token is None:
        if not isinstance(tariff_code, str):
            raise PurchaseConfirmationError("Подтверждение устарело. Открой тариф заново.")
        tariff_code = tariff_code.upper()

    async with db_connection() as db:

        try:
            await db.execute("BEGIN IMMEDIATE")
            current_time = get_current_time()

            if intent_token is not None:
                cursor = await db.execute("""
                    SELECT tariff_code,state,expires_at,quote_json FROM purchase_intents
                    WHERE token=? AND telegram_id=?
                """, (intent_token,telegram_id))
                intent = await cursor.fetchone()
                if not intent:
                    raise PurchaseConfirmationError("Подтверждение устарело. Открой тариф заново.")
                if intent[1] == "completed":
                    raise PurchaseAlreadyConfirmedError("Эта покупка уже подтверждена. Повторного списания нет.")
                if await maintenance_enabled(db):
                    raise MaintenanceError()
                if intent[1] != "pending" or intent[2] <= current_time:
                    raise PurchaseConfirmationError("Подтверждение устарело. Открой тариф заново.")
                tariff_code = intent[0]
                if tariff_code in PAID_TARIFF_CODES and os.getenv("NORDKEY_STARS_PUBLIC_ENABLED","false").strip().lower() in {"1","true","yes"}:
                    raise PurchaseConfirmationError("Открой тариф заново для оплаты через Stars.")
                # Check changes to price, terms and subscription (renewal/promo/revoke)
                # under the same transaction, before touching funds or START history.
                try:
                    current_quote = await _purchase_quote(db,telegram_id,tariff_code,current_time)
                except StartAlreadyUsedError:
                    raise
                except ValueError:
                    raise PurchaseConfirmationError("Условия покупки изменились. Открой тариф заново.") from None
                if _encode_quote(current_quote) != intent[3]:
                    raise PurchaseConfirmationError("Условия покупки изменились. Открой тариф заново.")

            if await maintenance_enabled(db):
                raise MaintenanceError()
            # Проверяем наличие пользователя.
            cursor = await db.execute("""
                SELECT balance
                FROM users
                WHERE telegram_id = ?
            """, (telegram_id,))

            user = await cursor.fetchone()

            if user is None:
                raise ValueError("Пользователь не найден.")

            balance = user[0]

            # Получаем тариф.
            cursor = await db.execute("""
                SELECT *
                FROM tariffs
                WHERE code = ?
                    AND is_active = 1
            """, (tariff_code,))

            tariff = await cursor.fetchone()

            if tariff is None:
                raise ValueError("Тариф не найден или отключён.")

            (
                tariff_id,
                code,
                name,
                price,
                duration_days,
                device_limit,
                traffic_limit_bytes,
                server_access,
                is_active,
                created_at,
                updated_at
            ) = tariff

            # Защита от повторной активации, включая старые callback-кнопки.
            # Запись выполняется в той же транзакции, что и сама подписка;
            # PRIMARY KEY и BEGIN IMMEDIATE защищают от одновременных запросов.
            if tariff_code == "START":
                cursor = await db.execute("""
                    INSERT INTO start_activations (telegram_id, activated_at)
                    VALUES (?, ?)
                    ON CONFLICT(telegram_id) DO NOTHING
                """, (telegram_id, current_time))
                if cursor.rowcount == 0:
                    raise StartAlreadyUsedError()

            # Проверяем существующую активную подписку.
            cursor = await db.execute("""
                SELECT id, tariff_code, expires_at
                FROM subscriptions
                WHERE telegram_id = ?
                    AND status = 'active'
                LIMIT 1
            """, (telegram_id,))

            active_subscription = await cursor.fetchone()

            # Если подписка уже закончилась,
            # меняем её статус на expired.
            if (
                active_subscription is not None
                and active_subscription[2] <= current_time
            ):
                await db.execute("""
                    UPDATE subscriptions
                    SET status = 'expired',
                        updated_at = ?
                    WHERE id = ?
                """, (
                    current_time,
                    active_subscription[0]
                ))

                active_subscription = None

            # START -> платный тариф разрешён. Между платными тарифами
            # сохраняем прежнее ограничение на смену тарифа.
            is_start_upgrade = (
                active_subscription is not None
                and active_subscription[1] == "START"
                and tariff_code in PAID_TARIFF_CODES
            )
            if (
                active_subscription is not None
                and active_subscription[1] != tariff_code
                and not is_start_upgrade
            ):
                raise ValueError(
                    "У тебя уже действует другой тариф. "
                    "Смена тарифа пока не поддерживается."
                )

            # Проверяем баланс до отмены бесплатной подписки.
            if balance < price:
                raise ValueError(
                    "Недостаточно средств на балансе."
                )

            if is_start_upgrade:
                # Сохраняем историю START, но прекращаем доступ по нему.
                # Новый платный период начнётся сейчас, а не в конце START.
                await db.execute("""
                    UPDATE subscriptions
                    SET status = 'cancelled',
                        updated_at = ?
                    WHERE id = ?
                """, (current_time, active_subscription[0]))
                active_subscription = None

            # Списываем стоимость тарифа.
            if price > 0:

                await db.execute("""
                    UPDATE users
                    SET balance = balance - ?,
                        updated_at = ?
                    WHERE telegram_id = ?
                """, (
                    price,
                    current_time,
                    telegram_id
                ))

            # ----------------------------------
            # ПРОДЛЕНИЕ СУЩЕСТВУЮЩЕЙ ПОДПИСКИ
            # ----------------------------------

            if active_subscription is not None:

                subscription_id = active_subscription[0]

                # Продление начинается от текущей даты окончания,
                # а не от момента покупки.
                period_start = active_subscription[2]

                period_end = get_datetime_after_days(
                    duration_days,
                    period_start
                )

                await db.execute("""
                    UPDATE subscriptions
                    SET expires_at = ?,
                        updated_at = ?
                    WHERE id = ?
                """, (
                    period_end,
                    current_time,
                    subscription_id
                ))

                is_extension = True

            # ----------------------------------
            # СОЗДАНИЕ НОВОЙ ПОДПИСКИ
            # ----------------------------------

            else:

                period_start = current_time

                period_end = get_datetime_after_days(
                    duration_days,
                    period_start
                )

                cursor = await db.execute("""
                    INSERT INTO subscriptions (
                        telegram_id,
                        tariff_code,
                        status,
                        started_at,
                        expires_at,
                        created_at,
                        updated_at
                    )
                    VALUES (?, ?, 'active', ?, ?, ?, ?)
                """, (
                    telegram_id,
                    tariff_code,
                    period_start,
                    period_end,
                    current_time,
                    current_time
                ))

                subscription_id = cursor.lastrowid

                is_extension = False

            # ----------------------------------
            # СОЗДАНИЕ НОВОГО 30-ДНЕВНОГО ПЕРИОДА
            # ----------------------------------

            # При раннем продлении новый период начинается
            # после окончания предыдущего.
            # Поэтому оставшийся трафик не теряется.

            await db.execute("""
                INSERT INTO subscription_periods (
                    subscription_id,
                    starts_at,
                    ends_at,
                    traffic_limit_bytes,
                    traffic_used_bytes,
                    created_at
                )
                VALUES (?, ?, ?, ?, 0, ?)
            """, (
                subscription_id,
                period_start,
                period_end,
                traffic_limit_bytes,
                current_time
            ))

            # ----------------------------------
            # ЗАПИСЬ ФИНАНСОВОЙ ОПЕРАЦИИ
            # ----------------------------------

            # Бесплатный START не создаёт финансовую
            # операцию с нулевой суммой.
            if price > 0:

                description = (
                    f"Покупка тарифа {name}"
                    if not is_extension
                    else f"Продление тарифа {name}"
                )

                await db.execute("""
                    INSERT INTO transactions (
                        telegram_id,
                        transaction_type,
                        amount,
                        description,
                        created_at
                    )
                    VALUES (?, 'purchase', ?, ?, ?)
                """, (
                    telegram_id,
                    price,
                    description,
                    current_time
                ))

            if intent_token is not None:
                confirmed = await db.execute("""
                    UPDATE purchase_intents
                    SET state='completed',completed_at=?,subscription_id=?,result_expires_at=?
                    WHERE token=? AND telegram_id=? AND state='pending'
                """, (current_time,subscription_id,period_end,intent_token,telegram_id))
                if confirmed.rowcount != 1:
                    raise PurchaseConfirmationError("Подтверждение устарело. Открой тариф заново.")

            await db.commit()

            logger.info(
                "Тариф %s активирован: user=%s, subscription=%s",
                tariff_code,
                telegram_id,
                subscription_id
            )

            return {
                "subscription_id": subscription_id,
                "tariff_code": tariff_code,
                "tariff_name": name,
                "price": price,
                "expires_at": period_end,
                "is_extension": is_extension,
                "device_limit": device_limit,
                "traffic_limit_bytes": traffic_limit_bytes,
                "server_access": server_access,
            }

        except Exception:
            await db.rollback()
            raise


# ==========================================
# ПОЛУЧЕНИЕ УСТРОЙСТВ ПОДПИСКИ
# ==========================================

async def get_subscription_devices(
    telegram_id: int
) -> list[dict]:
    """Возвращает устройства текущей активной подписки."""

    subscription = await get_active_subscription(telegram_id)

    if subscription is None:
        return []

    async with db_connection() as db:

        db.row_factory = aiosqlite.Row

        cursor = await db.execute("""
            SELECT *
            FROM subscription_devices
            WHERE subscription_id = ?
                AND is_active = 1
            ORDER BY id ASC
        """, (subscription["subscription_id"],))

        devices = await cursor.fetchall()

        return [dict(device) for device in devices]


# ==========================================
# ДОБАВЛЕНИЕ УСТРОЙСТВА
# ==========================================

async def add_subscription_device(
    telegram_id: int,
    device_key: str,
    label: str | None = None,
    external_client_id: str | None = None
) -> int:
    """
    Добавляет устройство в активную подписку.

    Количество устройств ограничивается тарифом.

    device_key должен быть уникальным идентификатором
    устройства, полученным из будущей интеграции с 3X-UI.
    """

    if not device_key or not device_key.strip():
        raise ValueError("Не указан идентификатор устройства.")

    current_time = get_current_time()

    async with db_connection() as db:

        try:
            await db.execute("BEGIN IMMEDIATE")

            cursor = await db.execute("""
                SELECT
                    s.id,
                    t.device_limit
                FROM subscriptions s
                JOIN tariffs t
                    ON t.code = s.tariff_code
                WHERE s.telegram_id = ?
                    AND s.status = 'active'
                    AND s.expires_at > ?
                LIMIT 1
            """, (
                telegram_id,
                current_time
            ))

            subscription = await cursor.fetchone()

            if subscription is None:
                raise ValueError("У пользователя нет активной подписки.")

            subscription_id, device_limit = subscription

            # Проверяем, не было ли устройство добавлено раньше.
            cursor = await db.execute("""
                SELECT id, is_active
                FROM subscription_devices
                WHERE subscription_id = ?
                    AND device_key = ?
            """, (
                subscription_id,
                device_key
            ))

            existing_device = await cursor.fetchone()

            if existing_device is not None:

                device_id, is_active = existing_device

                if is_active:
                    await db.execute("""
                        UPDATE subscription_devices
                        SET label = ?,
                            external_client_id = ?,
                            last_seen_at = ?
                        WHERE id = ?
                    """, (
                        label,
                        external_client_id,
                        current_time,
                        device_id
                    ))

                    await db.commit()
                    return device_id

            # Считаем уже подключённые устройства.
            cursor = await db.execute("""
                SELECT COUNT(*)
                FROM subscription_devices
                WHERE subscription_id = ?
                    AND is_active = 1
            """, (subscription_id,))

            active_count = (await cursor.fetchone())[0]

            if active_count >= device_limit:
                raise ValueError(
                    "Достигнут лимит устройств твоего тарифа."
                )

            # Возвращаем ранее отключённое устройство.
            if existing_device is not None:

                device_id = existing_device[0]

                await db.execute("""
                    UPDATE subscription_devices
                    SET is_active = 1,
                        label = ?,
                        external_client_id = ?,
                        last_seen_at = ?
                    WHERE id = ?
                """, (
                    label,
                    external_client_id,
                    current_time,
                    device_id
                ))

            # Добавляем новое устройство.
            else:

                cursor = await db.execute("""
                    INSERT INTO subscription_devices (
                        subscription_id,
                        device_key,
                        external_client_id,
                        label,
                        is_active,
                        first_seen_at,
                        last_seen_at
                    )
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                """, (
                    subscription_id,
                    device_key,
                    external_client_id,
                    label,
                    current_time,
                    current_time
                ))

                device_id = cursor.lastrowid

            await db.commit()

            return device_id

        except Exception:
            await db.rollback()
            raise


# ==========================================
# ОТКЛЮЧЕНИЕ УСТРОЙСТВА
# ==========================================

async def remove_subscription_device(
    telegram_id: int,
    device_id: int
) -> bool:
    """Отключает устройство от активной подписки."""

    current_time = get_current_time()

    async with db_connection() as db:

        cursor = await db.execute("""
            UPDATE subscription_devices
            SET is_active = 0,
                last_seen_at = ?
            WHERE id = ?
                AND subscription_id IN (
                    SELECT id
                    FROM subscriptions
                    WHERE telegram_id = ?
                )
                AND is_active = 1
        """, (
            current_time,
            device_id,
            telegram_id
        ))

        await db.commit()

        return cursor.rowcount == 1


# ==========================================
# УЧЁТ ТРАФИКА
# ==========================================

async def record_traffic_usage(
    telegram_id: int,
    upload_bytes: int,
    download_bytes: int,
    source_event_id: str | None = None
) -> dict:
    """
    Записывает использованный трафик.

    upload_bytes и download_bytes — прирост трафика
    с момента предыдущего обновления статистики.

    source_event_id — уникальный ID события от внешней
    системы. Он защищает от повторного учёта одного события.

    Функция ведёт учёт, но сама по себе не блокирует
    интернет при достижении лимита. Это будет реализовано
    через интеграцию с 3X-UI.
    """

    if (
        not isinstance(upload_bytes, int)
        or isinstance(upload_bytes, bool)
        or upload_bytes < 0
    ):
        raise ValueError("Некорректное значение upload_bytes.")

    if (
        not isinstance(download_bytes, int)
        or isinstance(download_bytes, bool)
        or download_bytes < 0
    ):
        raise ValueError("Некорректное значение download_bytes.")

    if upload_bytes + download_bytes <= 0:
        raise ValueError("Объём трафика должен быть больше нуля.")

    current_time = get_current_time()

    async with db_connection() as db:

        try:
            await db.execute("BEGIN IMMEDIATE")

            # Находим активную подписку.
            cursor = await db.execute("""
                SELECT id
                FROM subscriptions
                WHERE telegram_id = ?
                    AND status = 'active'
                    AND expires_at > ?
                LIMIT 1
            """, (
                telegram_id,
                current_time
            ))

            subscription = await cursor.fetchone()

            if subscription is None:
                raise ValueError("Активная подписка не найдена.")

            subscription_id = subscription[0]

            # Находим текущий 30-дневный период.
            cursor = await db.execute("""
                SELECT
                    id,
                    traffic_limit_bytes,
                    traffic_used_bytes
                FROM subscription_periods
                WHERE subscription_id = ?
                    AND starts_at <= ?
                    AND ends_at > ?
                ORDER BY starts_at DESC
                LIMIT 1
            """, (
                subscription_id,
                current_time,
                current_time
            ))

            period = await cursor.fetchone()

            if period is None:
                raise ValueError("Текущий период подписки не найден.")

            period_id, traffic_limit, traffic_used = period

            # Проверяем, не учитывали ли это событие раньше.
            if source_event_id:

                cursor = await db.execute("""
                    SELECT id
                    FROM traffic_usage
                    WHERE source_event_id = ?
                """, (source_event_id,))

                if await cursor.fetchone():
                    await db.rollback()

                    return {
                        "duplicate": True,
                        "used_bytes": traffic_used,
                        "limit_bytes": traffic_limit,
                        "within_limit": (
                            traffic_limit is None
                            or traffic_used <= traffic_limit
                        )
                    }

            # Записываем событие трафика.
            await db.execute("""
                INSERT INTO traffic_usage (
                    subscription_id,
                    period_id,
                    upload_bytes,
                    download_bytes,
                    source_event_id,
                    recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                subscription_id,
                period_id,
                upload_bytes,
                download_bytes,
                source_event_id,
                current_time
            ))

            # Обновляем общий использованный трафик периода.
            total_increment = upload_bytes + download_bytes

            await db.execute("""
                UPDATE subscription_periods
                SET traffic_used_bytes = traffic_used_bytes + ?
                WHERE id = ?
            """, (
                total_increment,
                period_id
            ))

            new_usage = traffic_used + total_increment

            within_limit = (
                traffic_limit is None
                or new_usage <= traffic_limit
            )

            await db.commit()

            return {
                "duplicate": False,
                "used_bytes": new_usage,
                "limit_bytes": traffic_limit,
                "within_limit": within_limit
            }

        except Exception:
            await db.rollback()
            raise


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
    """

    validate_positive_integer(amount, "Сумма пополнения")

    deposit_id = uuid.uuid4().hex
    current_time = get_current_time()

    async with db_connection() as db:

        await db.execute("""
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

    Вызывать можно только после проверки подлинного
    уведомления от платёжного провайдера.

    True — деньги зачислены.
    False — заявка уже была оплачена.
    """

    if not deposit_id or not provider_payment_id:
        raise ValueError("Не указан ID заявки или платежа.")

    async with db_connection() as db:

        try:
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

            if status == "paid":
                await db.rollback()
                return False

            if status != "pending":
                raise ValueError("Заявка не ожидает оплаты.")

            current_time = get_current_time()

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

            await db.commit()

            logger.info(
                "Баланс пополнен: user=%s, amount=%s коп.",
                telegram_id,
                amount
            )

            return True

        except Exception:
            await db.rollback()
            raise


# ==========================================
# ИСТОРИЯ ОПЕРАЦИЙ
# ==========================================

async def get_transactions(
    telegram_id: int,
    limit: int = 10
) -> list[dict]:
    """Возвращает последние финансовые операции пользователя."""

    validate_positive_integer(limit, "Лимит")

    async with db_connection() as db:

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


# ==========================================
# СОСТОЯНИЕ КЛИЕНТОВ 3X-UI
# ==========================================

async def get_vpn_clients(telegram_id: int) -> list[dict]:
    async with db_connection() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM vpn_clients WHERE telegram_id = ?", (telegram_id,)
        )
        return [dict(row) for row in await cursor.fetchall()]


async def get_or_create_vpn_client(telegram_id: int, inbound_id: int, server_id: str = "primary") -> dict:
    async with db_connection() as db:
        db.row_factory = aiosqlite.Row
        client_id = str(uuid.uuid4())
        email = f"nordkey-{client_id}"
        await db.execute("""
            INSERT INTO vpn_clients (telegram_id, server_id, inbound_id, client_id, email, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id, server_id, inbound_id) DO NOTHING
        """, (telegram_id, server_id, inbound_id, client_id, email, get_current_time()))
        # Снова помечаем запись как потенциально активную до удалённой операции.
        # Даже если запрос оборвётся, её можно будет безопасно сверить.
        await db.execute("""
            UPDATE vpn_clients SET enabled = 1, synced_expires_at = NULL, synced_tariff_code = NULL, updated_at = ?
            WHERE telegram_id = ? AND server_id = ? AND inbound_id = ?
        """, (get_current_time(), telegram_id, server_id, inbound_id))
        cursor = await db.execute("""
            SELECT * FROM vpn_clients WHERE telegram_id = ? AND server_id = ? AND inbound_id = ?
        """, (telegram_id, server_id, inbound_id))
        row = dict(await cursor.fetchone())
        await db.commit()
        return row


async def save_vpn_client_sync(
    telegram_id: int, inbound_id: int, enabled: bool,
    expires_at: str | None = None, tariff_code: str | None = None,
    traffic_used_bytes: int | None = None,
    server_id: str = "primary",
) -> None:
    async with db_connection() as db:
        await db.execute("""
            UPDATE vpn_clients
            SET enabled = ?, synced_expires_at = ?, synced_tariff_code = ?,
                traffic_used_bytes = COALESCE(?, traffic_used_bytes),
                updated_at = ?
            WHERE telegram_id = ? AND server_id = ? AND inbound_id = ?
        """, (
            int(enabled), expires_at, tariff_code, traffic_used_bytes,
            get_current_time(), telegram_id, server_id, inbound_id
        ))
        await db.commit()


async def get_vpn_pending_users(inbounds: dict[str, int]) -> list[int]:
    """Доступы без подтверждённой синхронизации, а также истёкшие ключи."""
    now = get_current_time()
    async with db_connection() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT telegram_id, tariff_code, expires_at
            FROM subscriptions WHERE status = 'active' AND expires_at > ?
        """, (now,))
        active = {row["telegram_id"]: dict(row) for row in await cursor.fetchall()}
        cursor = await db.execute("SELECT * FROM vpn_clients WHERE enabled = 1")
        clients = {}
        for row in await cursor.fetchall():
            clients.setdefault(row["telegram_id"], []).append(dict(row))
        pending = []
        for uid in sorted(set(active) | set(clients)):
            sub = active.get(uid)
            rows = clients.get(uid, [])
            if sub is None:
                if rows:
                    pending.append(uid)
                continue
            target = inbounds.get(sub["tariff_code"])
            if target is None:
                continue
            if len(rows) != 1 or not any(
                row["server_id"] == "primary" and row["inbound_id"] == target
                and row["synced_expires_at"] == sub["expires_at"]
                and row["synced_tariff_code"] == sub["tariff_code"]
                for row in rows
            ):
                pending.append(uid)
        return pending


async def get_admin_stats() -> dict:
    """Сводка без персональных данных или ключей."""
    now = get_current_time()
    async with db_connection() as conn:
        async def scalar(sql, params=()):
            cursor = await conn.execute(sql, params)
            return (await cursor.fetchone())[0]
        cursor = await conn.execute("""
            SELECT tariff_code, COUNT(*) FROM subscriptions
            WHERE status = 'active' AND expires_at > ?
            GROUP BY tariff_code
        """, (now,))
        active = dict(await cursor.fetchall())
        return {
            "users": await scalar("SELECT COUNT(*) FROM users"),
            "new_24h": await scalar("SELECT COUNT(*) FROM users WHERE created_at>=?", (get_datetime_after_days(-1,now),)),
            "new_7d": await scalar("SELECT COUNT(*) FROM users WHERE created_at>=?", (get_datetime_after_days(-7,now),)),
            "active": active,
            "expired": await scalar("SELECT COUNT(*) FROM subscriptions WHERE status = 'expired' OR (status = 'active' AND expires_at <= ?)", (now,)),
            "vpn_enabled": await scalar("SELECT COUNT(*) FROM vpn_clients WHERE enabled = 1"),
            "referrals": await scalar("SELECT COUNT(*) FROM referral_invites"),
        }


async def get_due_subscription_notices(limit: int = 50) -> list[dict]:
    """Только ближайшие сроки и недавнее истечение, без рассылки старых событий."""
    now = get_current_time()
    yesterday = get_datetime_after_days(-1, now)
    tomorrow = get_datetime_after_days(1, now)
    in_three_days = get_datetime_after_days(3, now)
    async with db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute("""
            WITH due AS (
                SELECT id AS subscription_id, telegram_id, tariff_code, expires_at,
                    CASE WHEN expires_at <= ? THEN 'expired'
                         WHEN expires_at <= ? THEN '1d' ELSE '3d' END AS stage
                FROM subscriptions
                WHERE status IN ('active','expired') AND expires_at > ? AND expires_at <= ?
                  AND (status='active' OR expires_at<=?)
            )
            SELECT d.*, u.first_name FROM due d JOIN users u ON u.telegram_id=d.telegram_id
            WHERE NOT EXISTS (SELECT 1 FROM subscriptions newer WHERE newer.telegram_id=d.telegram_id
                  AND newer.id<>d.subscription_id AND newer.status='active' AND newer.expires_at>?)
              AND NOT EXISTS (
                SELECT 1 FROM subscription_notices n
                WHERE n.subscription_id=d.subscription_id AND n.expires_at=d.expires_at
                  AND n.stage=d.stage
            )
            ORDER BY expires_at, subscription_id LIMIT ?
        """, (now, tomorrow, yesterday, in_three_days, now, now, limit))
        return [dict(row) for row in await cursor.fetchall()]


async def notice_is_current(notice: dict) -> bool:
    async with db_connection() as conn:
        cursor = await conn.execute("""
            SELECT 1 FROM subscriptions
            WHERE id=? AND telegram_id=? AND expires_at=?
              AND (status='active' OR (status='expired' AND ?='expired'))
              AND NOT EXISTS (SELECT 1 FROM subscriptions newer WHERE newer.telegram_id=? AND newer.id<>?
                  AND newer.status='active' AND newer.expires_at>?)
        """, (notice["subscription_id"],notice["telegram_id"],notice["expires_at"],notice["stage"],
                   notice["telegram_id"],notice["subscription_id"],get_current_time()))
        return await cursor.fetchone() is not None


async def save_subscription_notice(notice: dict) -> None:
    async with db_connection() as conn:
        await conn.execute("""
            INSERT OR IGNORE INTO subscription_notices (subscription_id, expires_at, stage, sent_at)
            VALUES (?, ?, ?, ?)
        """, (notice["subscription_id"], notice["expires_at"], notice["stage"], get_current_time()))
        await conn.commit()


async def get_admin_users(page: int = 1, page_size: int = 10) -> tuple[list[dict], int]:
    """Пагинация владельца; не возвращает UUID, ключи или API-токены."""
    if not 1 <= page <= 100000 or not 1 <= page_size <= 20:
        raise ValueError("Некорректная страница.")
    async with db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT COUNT(*) FROM users")
        total = (await cur.fetchone())[0]
        cur = await conn.execute("""
            SELECT telegram_id, username, first_name, balance FROM users
            ORDER BY id DESC LIMIT ? OFFSET ?
        """, (page_size, (page - 1) * page_size))
        return [dict(row) for row in await cur.fetchall()], total


def normalize_promo_code(value: str) -> str:
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        raise ValueError("Промокод: 3–32 латинских буквы, цифры, дефис или подчёркивание.")
    return code


async def admin_credit_test_balance(admin_id: int, telegram_id: int, amount: int, action_id: str) -> bool:
    """Тестовое начисление без записи о реальном платеже; amount в копейках."""
    validate_positive_integer(amount, "Сумма")
    if amount > 1_000_000 or amount % 100 or not action_id:
        raise ValueError("Тестовое начисление: от 1 до 10 000 целых рублей.")
    async with db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            now = get_current_time()
            cur = await conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,))
            if await cur.fetchone() is None:
                raise ValueError("Пользователь не найден.")
            cur = await conn.execute("""
                INSERT INTO admin_test_credits (action_id, admin_id, telegram_id, amount, created_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(action_id) DO NOTHING
            """, (action_id, admin_id, telegram_id, amount, now))
            if cur.rowcount != 1:
                await conn.rollback()
                return False
            await conn.execute("UPDATE users SET balance=balance+?, updated_at=? WHERE telegram_id=?",
                               (amount, now, telegram_id))
            await conn.execute("""
                INSERT INTO transactions (telegram_id,transaction_type,amount,description,created_at)
                VALUES (?, 'test_credit', ?, 'Тестовое начисление (не платёж)', ?)
            """, (telegram_id, amount, now))
            await write_admin_audit(conn,admin_id,"test_credit",str(telegram_id),amount)
            await conn.commit()
            return True
        except Exception:
            await conn.rollback()
            raise


async def create_promo(code: str, tariff_code: str, days: int, max_uses: int, *, owner_id: int | None = None) -> str:
    code = normalize_promo_code(code)
    tariff_code = tariff_code.upper()
    if tariff_code not in PAID_TARIFF_CODES:
        raise ValueError("Промокоды доступны только для STANDARD и PREMIUM.")
    if not 1 <= days <= 365 or not 1 <= max_uses <= 10000:
        raise ValueError("Дни: 1–365; активации: 1–10000.")
    async with db_connection() as conn:
        cur = await conn.execute("""
            INSERT INTO promo_codes (code,tariff_code,days,max_uses,created_at)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(code) DO NOTHING
        """, (code, tariff_code, days, max_uses, get_current_time()))
        if cur.rowcount != 1:
            raise ValueError("Такой промокод уже существует.")
        if owner_id is not None:
            await write_admin_audit(conn,owner_id,"promo_create",tariff_code,days)
        await conn.commit()
    return code


async def list_promos(limit: int = 20) -> list[dict]:
    async with db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("""
            SELECT p.*, (SELECT COUNT(*) FROM promo_redemptions r WHERE r.code=p.code) AS used
            FROM promo_codes p ORDER BY created_at DESC, code LIMIT ?
        """, (limit,))
        return [dict(row) for row in await cur.fetchall()]


async def disable_promo(code: str, *, owner_id: int | None = None) -> bool:
    code = normalize_promo_code(code)
    async with db_connection() as conn:
        cur = await conn.execute("UPDATE promo_codes SET enabled=0 WHERE code=? AND enabled=1", (code,))
        if cur.rowcount == 1 and owner_id is not None:
            await write_admin_audit(conn,owner_id,"promo_disable")
        await conn.commit()
        return cur.rowcount == 1


async def redeem_promo(telegram_id: int, code: str) -> dict:
    """Одна активация кода на пользователя; все изменения атомарны."""
    code = normalize_promo_code(code)
    now = get_current_time()
    async with db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        try:
            if await maintenance_enabled(conn):
                raise MaintenanceError()
            cur = await conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,))
            if await cur.fetchone() is None:
                raise ValueError("Сначала отправь /start.")
            cur = await conn.execute("""
                SELECT p.*, t.traffic_limit_bytes
                FROM promo_codes p JOIN tariffs t ON t.code=p.tariff_code
                WHERE p.code=? AND p.enabled=1 AND t.is_active=1
            """, (code,))
            promo = await cur.fetchone()
            if promo is None:
                raise ValueError("Промокод недоступен.")
            cur = await conn.execute("SELECT 1 FROM promo_redemptions WHERE code=? AND telegram_id=?", (code, telegram_id))
            if await cur.fetchone() is not None:
                raise ValueError("Ты уже активировал этот промокод.")
            cur = await conn.execute("SELECT COUNT(*) FROM promo_redemptions WHERE code=?", (code,))
            if (await cur.fetchone())[0] >= promo["max_uses"]:
                raise ValueError("Лимит активаций промокода исчерпан.")
            cur = await conn.execute("""
                SELECT id, tariff_code, expires_at FROM subscriptions
                WHERE telegram_id=? AND status='active'
            """, (telegram_id,))
            active = await cur.fetchone()
            if active and active["expires_at"] <= now:
                await conn.execute("UPDATE subscriptions SET status='expired',updated_at=? WHERE id=?", (now,active["id"]))
                active = None
            if active and active["tariff_code"] != promo["tariff_code"]:
                if active["tariff_code"] != "START":
                    raise ValueError("Промокод не подходит к текущему платному тарифу.")
                await conn.execute("UPDATE subscriptions SET status='cancelled',updated_at=? WHERE id=?", (now,active["id"]))
                active = None
            period_start = active["expires_at"] if active else now
            period_end = get_datetime_after_days(promo["days"], period_start)
            if active:
                subscription_id = active["id"]
                await conn.execute("UPDATE subscriptions SET expires_at=?,updated_at=? WHERE id=?",
                                   (period_end, now, subscription_id))
            else:
                cur = await conn.execute("""
                    INSERT INTO subscriptions (telegram_id,tariff_code,status,started_at,expires_at,created_at,updated_at)
                    VALUES (?, ?, 'active', ?, ?, ?, ?)
                """, (telegram_id, promo["tariff_code"], now, period_end, now, now))
                subscription_id = cur.lastrowid
            await conn.execute("""
                INSERT INTO subscription_periods (subscription_id,starts_at,ends_at,traffic_limit_bytes,traffic_used_bytes,created_at)
                VALUES (?, ?, ?, ?, 0, ?)
            """, (subscription_id, period_start, period_end, promo["traffic_limit_bytes"], now))
            await conn.execute("""
                INSERT INTO promo_redemptions (code,telegram_id,subscription_id,redeemed_at)
                VALUES (?, ?, ?, ?)
            """, (code, telegram_id, subscription_id, now))
            await conn.commit()
            return {"tariff_code": promo["tariff_code"], "days": promo["days"], "expires_at": period_end}
        except Exception:
            await conn.rollback()
            raise


async def get_referral_summary(telegram_id: int) -> dict | None:
    """Создаёт постоянную персональную ссылку и возвращает только агрегаты."""
    async with db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,))
        if await cur.fetchone() is None:
            await conn.rollback()
            return None
        await conn.execute("""
            INSERT INTO referral_links (telegram_id,token,created_at)
            VALUES (?, ?, ?) ON CONFLICT(telegram_id) DO NOTHING
        """, (telegram_id, uuid.uuid4().hex, get_current_time()))
        cur = await conn.execute("SELECT token FROM referral_links WHERE telegram_id=?", (telegram_id,))
        token = (await cur.fetchone())[0]
        cur = await conn.execute("""
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN awarded_at IS NOT NULL THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(reward_days),0)
            FROM referral_invites WHERE inviter_id=?
        """, (telegram_id,))
        invited, rewarded, days = await cur.fetchone()
        await conn.commit()
        return {"token": token, "invited": invited, "rewarded": rewarded, "reward_days": days}


async def get_pending_referral_notices(limit: int = 50) -> list[dict]:
    async with db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("""
            SELECT n.invited_id, n.kind, n.days, r.inviter_id
            FROM referral_notices n JOIN referral_invites r ON r.invited_id=n.invited_id
            WHERE n.processed_at IS NULL AND n.next_attempt_at <= ?
            ORDER BY n.created_at, n.invited_id, n.kind LIMIT ?
        """, (get_current_time(), limit))
        return [dict(row) for row in await cur.fetchall()]


async def finish_referral_notice(notice: dict) -> None:
    async with db_connection() as conn:
        await conn.execute("""
            UPDATE referral_notices SET processed_at=?
            WHERE invited_id=? AND kind=? AND processed_at IS NULL
        """, (get_current_time(), notice["invited_id"], notice["kind"]))
        await conn.commit()


async def retry_referral_notice(notice: dict, delay_seconds: int = 60) -> None:
    next_at = (datetime.fromisoformat(get_current_time()) +
               timedelta(seconds=max(1, delay_seconds))).isoformat(timespec="seconds")
    async with db_connection() as conn:
        await conn.execute("""
            UPDATE referral_notices SET next_attempt_at=?
            WHERE invited_id=? AND kind=? AND processed_at IS NULL
        """, (next_at, notice["invited_id"], notice["kind"]))
        await conn.commit()

async def get_user_language(telegram_id: int) -> str:
    """Existing and unregistered users default to Russian."""
    async with db_connection() as conn:
        cur = await conn.execute("SELECT language FROM user_settings WHERE telegram_id=?", (telegram_id,))
        row = await cur.fetchone()
        return row[0] if row and row[0] in {"ru", "en"} else "ru"


async def set_user_language(telegram_id: int, code: str) -> bool:
    """Persist only explicit supported selections for registered users."""
    if code not in {"ru", "en"}:
        raise ValueError("Unsupported language.")
    async with db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (telegram_id,))
        if not await cur.fetchone():
            return False
        await conn.execute("""
            INSERT INTO user_settings (telegram_id,language) VALUES (?,?)
            ON CONFLICT(telegram_id) DO UPDATE SET language=excluded.language
        """, (telegram_id,code))
        await conn.commit()
        return True
