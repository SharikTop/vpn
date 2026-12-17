"""Persistent, debounced panel health and owner notification outbox."""
import asyncio
import logging
from aiogram.exceptions import TelegramRetryAfter
from database import db

logger = logging.getLogger(__name__)


async def record_probe(server_id, health):
    healthy = health.ok and health.xray_state not in {"stop", "error"}
    checked = health.checked_at.isoformat(timespec="seconds")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("""
            SELECT EXISTS(SELECT 1 FROM vpn_server_settings WHERE server_id=? AND enabled=1)
                OR EXISTS(SELECT 1 FROM vpn_clients WHERE server_id=? AND enabled=1)
        """, (server_id, server_id))
        active = bool((await cur.fetchone())[0])
        await cur.close()
        relevant = server_id == "primary" or active
        if not relevant:
            await conn.execute("DELETE FROM monitor_state WHERE server_id=?", (server_id,))
            await conn.execute("DELETE FROM monitor_events WHERE server_id=? AND delivered_at IS NULL", (server_id,))
            await conn.commit()
            return
        cur = await conn.execute("SELECT status,good,bad FROM monitor_state WHERE server_id=?", (server_id,))
        old, good, bad = await cur.fetchone() or ("unknown", 0, 0)
        await cur.close()
        good = min(good+1, 2) if healthy else 0
        bad = min(bad+1, 2) if not healthy else 0
        state = "up" if good == 2 else "down" if bad == 2 else old
        await conn.execute("""
            INSERT INTO monitor_state VALUES(?,?,?,?,?)
            ON CONFLICT(server_id) DO UPDATE SET status=excluded.status,good=excluded.good,
                bad=excluded.bad,checked_at=excluded.checked_at
        """, (server_id, state, good, bad, checked))
        if state != old and (state == "down" or old == "down"):
            await conn.execute("INSERT INTO monitor_events(server_id,status,created_at) VALUES(?,?,?)",
                               (server_id, state, checked))
        await conn.commit()


async def snapshot():
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT server_id,status,good,bad,checked_at FROM monitor_state ORDER BY server_id")
        states = {row[0]: row[1:] for row in await cur.fetchall()}
        cur = await conn.execute("SELECT COUNT(*) FROM monitor_events WHERE delivered_at IS NULL")
        pending = (await cur.fetchone())[0]
        return states, pending


async def deliver_once(bot, owner_id, server_ids):
    if not owner_id:
        return
    async with db.db_connection() as conn:
        cur = await conn.execute("""
            SELECT id,server_id,status,created_at FROM monitor_events
            WHERE delivered_at IS NULL ORDER BY id LIMIT 20
        """)
        events = await cur.fetchall()
    for event_id, sid, state, created in events:
        # Ignore events from deliberately removed/disabled empty panels.
        async with db.db_connection() as conn:
            cur = await conn.execute("""
                SELECT EXISTS(SELECT 1 FROM vpn_server_settings WHERE server_id=? AND enabled=1)
                    OR EXISTS(SELECT 1 FROM vpn_clients WHERE server_id=? AND enabled=1)
            """, (sid,sid))
            active = bool((await cur.fetchone())[0])
            await cur.close()
            relevant = sid in server_ids and (sid == "primary" or active)
        if sid=="@stars":
            title="🔴 Сверка Stars требует внимания" if state=="down" else "🟢 Сверка Stars восстановилась"
            await bot.send_message(owner_id,f"{title}\nСобытие: {created}\nПроверь /admin_stars_reconcile и /admin_stars_orders.",parse_mode=None)
        elif relevant:
            title = "🔴 Сбой проверки 3X-UI" if state == "down" else "🟢 Проверка 3X-UI восстановилась"
            await bot.send_message(owner_id, f"{title}\nСервер: {sid}\nСобытие: {created}\n"
                                   "Два последовательных замера. Это проверка панели/Xray, не тест VPN-туннеля.",
                                   parse_mode=None)
        async with db.db_connection() as conn:
            await conn.execute("UPDATE monitor_events SET delivered_at=? WHERE id=?", (db.get_current_time(),event_id))
            await conn.execute("DELETE FROM monitor_events WHERE delivered_at<?", (db.get_datetime_after_days(-30),))
            await conn.commit()


async def notification_worker(bot, owner_id, server_ids):
    if not owner_id:
        return
    while True:
        delay = 30
        try:
            await deliver_once(bot, owner_id, server_ids)
        except TelegramRetryAfter as error:
            delay = max(delay, error.retry_after)
        except Exception:
            logger.warning("Не удалось отправить уведомление мониторинга; повторим.")
        await asyncio.sleep(delay)


async def record_payment_check(complete, issues):
    """Reuse durable monitor outbox, but keep payment events distinct."""
    checked=db.get_current_time()
    healthy=bool(complete and not issues)
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        row=await (await conn.execute("SELECT status,good,bad FROM monitor_state WHERE server_id='@stars'")).fetchone()
        old,good,bad=row or ("unknown",0,0)
        good=min(good+1,2) if healthy else 0
        bad=min(bad+1,2) if not healthy else 0
        state="up" if good==2 else "down" if bad==2 else old
        await conn.execute("""INSERT INTO monitor_state VALUES('@stars',?,?,?,?)
            ON CONFLICT(server_id) DO UPDATE SET status=excluded.status,good=excluded.good,
            bad=excluded.bad,checked_at=excluded.checked_at""",(state,good,bad,checked))
        if state!=old and (state=="down" or old=="down"):
            await conn.execute("INSERT INTO monitor_events(server_id,status,created_at) VALUES('@stars',?,?)",(state,checked))
        await conn.commit()
