"""Owner operations, read-only traffic snapshots and local SQLite backups."""
import asyncio
import logging
import os
import secrets
import sqlite3
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

import aiosqlite
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from database import db
from services import security

logger = logging.getLogger(__name__)
AUDIENCES = {"ALL", "START", "STANDARD", "PREMIUM"}

async def init_operations():
    async with db.db_connection() as conn:
        await conn.executescript("""
        CREATE TABLE IF NOT EXISTS traffic_snapshots (
            client_id TEXT PRIMARY KEY, used INTEGER NOT NULL CHECK(used >= 0),
            measured_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS traffic_notices (
            subscription_id INTEGER NOT NULL, stage INTEGER NOT NULL,
            PRIMARY KEY(subscription_id, stage)
        );
        CREATE TABLE IF NOT EXISTS owner_actions (
            action_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
            telegram_id INTEGER NOT NULL, kind TEXT NOT NULL,
            amount INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcasts (
            id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, audience TEXT NOT NULL,
            body TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcast_recipients (
            broadcast_id TEXT NOT NULL REFERENCES broadcasts(id),
            telegram_id INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
            PRIMARY KEY(broadcast_id, telegram_id)
        );
        """)
        # A send interrupted by process death has unknown delivery, don't repeat it.
        await conn.execute("UPDATE broadcast_recipients SET state='unknown' WHERE state='sending'")
        await conn.commit()

async def save_snapshot(client_id, used):
    if type(used) is not int or used < 0:
        return
    async with db.db_connection() as conn:
        await conn.execute("""
            INSERT INTO traffic_snapshots VALUES (?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET used=excluded.used, measured_at=excluded.measured_at
        """, (client_id, used, db.get_current_time()))
        await conn.commit()

async def snapshot(client_id):
    async with db.db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM traffic_snapshots WHERE client_id=?", (client_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

async def traffic_rows():
    async with db.db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("""
            SELECT v.*, s.id AS subscription_id, t.traffic_limit_bytes
            FROM vpn_clients v JOIN subscriptions s ON s.telegram_id=v.telegram_id
            JOIN tariffs t ON t.code=s.tariff_code
            WHERE v.enabled=1 AND v.synced_tariff_code=s.tariff_code
            AND v.synced_expires_at=s.expires_at AND s.status='active' AND s.expires_at>?
            ORDER BY v.telegram_id
        """, (db.get_current_time(),))
        return [dict(r) for r in await cur.fetchall()]

async def traffic_alert(bot, row, used):
    limit = row["traffic_limit_bytes"]
    if not limit or used*100 < limit*80:
        return
    stage = 100 if used >= limit else 80
    async with db.db_connection() as conn:
        cur = await conn.execute("""
            SELECT 1 FROM subscriptions s JOIN tariffs t ON t.code=s.tariff_code
            WHERE s.id=? AND s.status='active' AND s.expires_at>? AND t.traffic_limit_bytes=?
              AND (? IS NULL OR s.expires_at=?)
        """, (row["subscription_id"], db.get_current_time(),limit,row.get("synced_expires_at"),row.get("synced_expires_at")))
        if not await cur.fetchone():
            return
        cur = await conn.execute("SELECT 1 FROM traffic_notices WHERE subscription_id=? AND stage>=?",
                                 (row["subscription_id"], stage))
        if await cur.fetchone():
            return
    try:
        lang = await db.get_user_language(row["telegram_id"])
        if lang == "en":
            msg = ("VPN traffic limit reached." if stage == 100
                   else "At least 80% of your VPN traffic allowance has been used.")
            text = "NORDKEY / Traffic\n\n" + msg + "\nCheck My subscription."
        else:
            msg = ("Лимит VPN-трафика исчерпан." if stage == 100
                   else "Использовано не менее 80% лимита VPN-трафика.")
            text = "NORDKEY / Трафик\n\n" + msg + "\nПроверь раздел «Моя подписка»."
        await bot.send_message(row["telegram_id"], text, parse_mode=None)
    except (TelegramForbiddenError, TelegramBadRequest):
        pass
    except Exception:
        return
    async with db.db_connection() as conn:
        await conn.execute("INSERT OR IGNORE INTO traffic_notices VALUES (?,?)", (row["subscription_id"], stage))
        await conn.commit()

async def traffic_worker(vpn_service, bot, notices):
    while True:
        try:
            for row in await traffic_rows():
                try:
                    used = await vpn_service.traffic(row)
                    if type(used) is int and used >= 0:
                        await save_snapshot(row["client_id"], used)
                        if notices:
                            await traffic_alert(bot, row, used)
                except Exception:
                    logger.warning("NordKey: не удалось обновить счётчик трафика.")
                await asyncio.sleep(0.25)
        except Exception:
            logger.warning("NordKey: ошибка фонового сбора трафика.")
        await asyncio.sleep(300)

async def search_users(query):
    pattern = "%" + query.lstrip("@").replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    async with db.db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("""
            SELECT telegram_id, username, first_name FROM users
            WHERE CAST(telegram_id AS TEXT)=? OR username LIKE ? ESCAPE '!'
            OR first_name LIKE ? ESCAPE '!' ORDER BY id DESC LIMIT 10
        """, (query, pattern, pattern))
        return [dict(r) for r in await cur.fetchall()]

async def change_access(owner, uid, days, action_id):
    """Extend current paid plan or revoke current access; never invent a payment."""
    if type(days) is not int or not 0 <= days <= 365:
        raise ValueError("Дни: 1–365; 0 — отключить.")
    now = db.get_current_time()
    async with db.db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT 1 FROM owner_actions WHERE action_id=?", (action_id,))
        if await cur.fetchone():
            return None
        cur = await conn.execute("""
            SELECT s.*, t.traffic_limit_bytes FROM subscriptions s JOIN tariffs t ON t.code=s.tariff_code
            WHERE s.telegram_id=? AND s.status='active' AND s.expires_at>?
        """, (uid, now))
        sub = await cur.fetchone()
        if not sub:
            raise ValueError("Нет действующей подписки.")
        if days and sub["tariff_code"] not in db.PAID_TARIFF_CODES:
            raise ValueError("START не продлевается. Используй платный промокод.")
        end = db.get_datetime_after_days(days, sub["expires_at"]) if days else now
        if days:
            await conn.execute("UPDATE subscriptions SET expires_at=?, updated_at=? WHERE id=?", (end, now, sub["id"]))
            await conn.execute("""
                INSERT INTO subscription_periods (subscription_id,starts_at,ends_at,traffic_limit_bytes,created_at)
                VALUES (?,?,?,?,?)
            """, (sub["id"], sub["expires_at"], end, sub["traffic_limit_bytes"], now))
        else:
            await conn.execute("UPDATE subscriptions SET status='cancelled',updated_at=? WHERE id=?", (now, sub["id"]))
        await conn.execute("INSERT INTO owner_actions VALUES (?,?,?,?,?,?)",
                           (action_id, owner, uid, "extend" if days else "revoke", days, now))
        await db.write_admin_audit(conn,owner,"extend" if days else "revoke",str(uid),days)
        await conn.commit()
        return end

async def draft_broadcast(owner, audience, body):
    if audience not in AUDIENCES or not body.strip() or len(body) > 1800:
        raise ValueError("ALL/START/STANDARD/PREMIUM; текст 1–1800 символов.")
    bid = secrets.token_hex(4)
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("INSERT INTO broadcasts VALUES (?,?,?,?,?,?)",
                           (bid, owner, audience, body, "draft", db.get_current_time()))
        if audience == "ALL":
            await conn.execute("INSERT INTO broadcast_recipients(broadcast_id,telegram_id) SELECT ?,telegram_id FROM users", (bid,))
        else:
            await conn.execute("""
                INSERT INTO broadcast_recipients(broadcast_id,telegram_id)
                SELECT ?,telegram_id FROM subscriptions WHERE status='active' AND expires_at>? AND tariff_code=?
            """, (bid, db.get_current_time(), audience))
        cur = await conn.execute("SELECT COUNT(*) FROM broadcast_recipients WHERE broadcast_id=?", (bid,))
        count = (await cur.fetchone())[0]
        await db.write_admin_audit(conn,owner,"broadcast_draft",bid,count)
        await conn.commit()
        return bid, count

async def confirm_broadcast(owner, bid):
    cutoff = (datetime.fromisoformat(db.get_current_time()) - timedelta(minutes=15)).isoformat()
    async with db.db_connection() as conn:
        cur = await conn.execute("""
            UPDATE broadcasts SET state='queued' WHERE id=? AND owner_id=? AND state='draft' AND created_at>=?
        """, (bid, owner, cutoff))
        if cur.rowcount == 1:
            await db.write_admin_audit(conn,owner,"broadcast_queue",bid)
        await conn.commit()
        return cur.rowcount == 1

async def broadcast_status(owner, bid):
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT state FROM broadcasts WHERE id=? AND owner_id=?", (bid, owner))
        row = await cur.fetchone()
        if not row:
            return None
        cur = await conn.execute("SELECT state, COUNT(*) FROM broadcast_recipients WHERE broadcast_id=? GROUP BY state", (bid,))
        return row[0], dict(await cur.fetchall())

async def broadcast_batch(bot, limit=30, pause=0.15):
    for _ in range(limit):
        async with db.db_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("""
                SELECT r.broadcast_id,r.telegram_id,b.body FROM broadcast_recipients r
                JOIN broadcasts b ON b.id=r.broadcast_id
                WHERE b.state='queued' AND r.state='pending' ORDER BY b.created_at,r.telegram_id LIMIT 1
            """)
            row = await cur.fetchone()
            if not row:
                await conn.execute("""UPDATE broadcasts SET state='done' WHERE state='queued'
                    AND NOT EXISTS (SELECT 1 FROM broadcast_recipients r WHERE r.broadcast_id=broadcasts.id
                    AND r.state IN ('pending','sending'))""")
                await conn.commit()
                return
            bid, uid, body = row
            await conn.execute("UPDATE broadcast_recipients SET state='sending' WHERE broadcast_id=? AND telegram_id=?", (bid, uid))
            await conn.commit()
        delay = 0
        try:
            await bot.send_message(uid, body, parse_mode=None)
            state = "sent"
        except TelegramRetryAfter as e:
            state, delay = "pending", e.retry_after
        except (TelegramForbiddenError, TelegramBadRequest):
            state = "failed"
        except Exception:
            state = "unknown"
        async with db.db_connection() as conn:
            await conn.execute("UPDATE broadcast_recipients SET state=? WHERE broadcast_id=? AND telegram_id=?", (state,bid,uid))
            await conn.commit()
        if delay:
            await asyncio.sleep(delay)
            return
        await asyncio.sleep(pause)

async def broadcast_worker(bot):
    while True:
        try:
            await broadcast_batch(bot)
        except Exception:
            logger.warning("NordKey: ошибка очереди рассылки.")
        await asyncio.sleep(3)

def backup_database(source: Path, folder: Path):
    """SQLite online backup, private directory, integrity check, atomic rename, 7 copies."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    fd, temp = tempfile.mkstemp(prefix=".backup-", dir=folder)
    os.close(fd)
    try:
        from contextlib import closing
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(temp)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed")
        target = folder / f"nordkey-{stamp}.sqlite3"
        os.replace(temp, target)
        for old in security.backup_files(folder)[7:]:
            old.unlink()
        return target
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

_backup_lock = asyncio.Lock()

async def make_backup():
    async with _backup_lock:
        return await asyncio.to_thread(backup_database, db.DB_PATH, db.DB_PATH.parent / "backups")

async def check_latest_backup():
    async with _backup_lock:
        folder = db.DB_PATH.parent / "backups"
        files = security.backup_files(folder)
        if not files:
            raise FileNotFoundError("Нет резервной копии.")
        return await asyncio.to_thread(security.verify_backup,files[0],folder)

async def backup_worker():
    while True:
        try:
            folder = db.DB_PATH.parent / "backups"
            newest = max((p.stat().st_mtime for p in security.backup_files(folder)), default=0)
            if datetime.now(timezone.utc).timestamp() - newest >= 86400:
                await make_backup()
        except Exception:
            logger.warning("NordKey: резервное копирование не выполнено.")
        await asyncio.sleep(3600)

async def debit_test_balance(owner, uid, amount, action_id):
    if type(amount) is not int or not 100 <= amount <= 1_000_000 or amount % 100:
        raise ValueError("Сумма: 1–10000 рублей.")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT 1 FROM owner_actions WHERE action_id=?", (action_id,))
        if await cur.fetchone():
            return False
        now = db.get_current_time()
        cur = await conn.execute("UPDATE users SET balance=balance-?,updated_at=? WHERE telegram_id=? AND balance>=?",
                                 (amount, now, uid, amount))
        if cur.rowcount != 1:
            raise ValueError("Пользователь не найден или недостаточно средств.")
        await conn.execute("INSERT INTO owner_actions VALUES (?,?,?,?,?,?)",
                           (action_id,owner,uid,"test_debit",amount,now))
        await conn.execute("""
            INSERT INTO transactions(telegram_id,transaction_type,amount,description,created_at)
            VALUES (?,'test_debit',?,'Тестовое административное списание',?)
        """, (uid,amount,now))
        await db.write_admin_audit(conn,owner,"test_debit",str(uid),amount)
        await conn.commit()
        return True


async def make_encrypted_export():
    from services import encrypted_backup
    async with _backup_lock:
        if encrypted_backup.key_status() != "ready":
            raise ValueError("Backup key not ready")
        # Private transient snapshot; normal scheduled backups are unchanged.
        def work():
            with tempfile.TemporaryDirectory(prefix=".export-source-", dir=db.DATA_DIR) as temporary:
                source = backup_database(db.DB_PATH, Path(temporary))
                return encrypted_backup.create(source, db.DATA_DIR / "exports")
        return await asyncio.to_thread(work)


async def check_encrypted_export():
    from services import encrypted_backup
    async with _backup_lock:
        files = encrypted_backup.exports(db.DATA_DIR / "exports")
        if not files:
            raise FileNotFoundError("No encrypted export")
        _, result, digest = await asyncio.to_thread(encrypted_backup.verified_data, files[0])
        return files[0], result, digest
