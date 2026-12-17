"""Owner-only local demo. Never talks to Telegram payment or VPN APIs.

All DB connections explicitly target a separate, marked synthetic database.
Never change database.db.DB_PATH, even temporarily.
"""
from contextlib import asynccontextmanager
import os
import re
import aiosqlite
from database import db
from services import stars

DEMO_MARKER = 0x4E4B4431
STATES = {
    "granted": "Оплачено (демо)", "needs_refund": "Требуется возврат",
    "refund_pending": "Ожидает возврата", "refunded": "Возвращено (демо)",
    "refunded_review": "Возврат, нужна сверка",
}


def path():
    folder=db.DATA_DIR.resolve()/"stars-demo"
    target=folder/"demo.sqlite3"
    if folder.is_symlink() or target.is_symlink():
        raise RuntimeError("Unsafe demo database location")
    live=db.DB_PATH.resolve()
    if target.resolve()==live or (target.exists() and live.exists() and target.samefile(live)):
        raise RuntimeError("Demo database overlaps production")
    return target


@asynccontextmanager
async def connect(*, initialize=False):
    target=path()
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    target.parent.chmod(0o700)
    try:
        fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        os.close(fd)
    except FileExistsError:
        pass
    # Re-check after directory/file creation.
    if path()!=target:
        raise RuntimeError("Demo database location changed")
    target.chmod(0o600)
    async with aiosqlite.connect(target) as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        async with conn.execute("PRAGMA application_id") as cur:
            marker=(await cur.fetchone())[0]
        if marker!=DEMO_MARKER and not (initialize and marker==0):
            raise RuntimeError("Not a NordKey demo database")
        yield conn


async def prepare(uid):
    """Create only synthetic data. Reject unmarked preexisting databases."""
    if type(uid) is not int or uid<=0:
        raise ValueError("Недопустимый владелец.")
    async with connect(initialize=True) as c:
        await c.execute("BEGIN IMMEDIATE")
        async with c.execute("PRAGMA application_id") as cur:
            marker=(await cur.fetchone())[0]
        if marker==0:
            async with c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'") as cur:
                if (await cur.fetchone())[0]:
                    raise RuntimeError("Unrecognized database, not modified")
            await c.execute(f"PRAGMA application_id={DEMO_MARKER}")
        elif marker!=DEMO_MARKER:
            raise RuntimeError("Not demo")
        # No production profile or balance data is copied. The tables expose
        # only fields the common Stars state machine needs.
        for sql in (
            "CREATE TABLE IF NOT EXISTS users(telegram_id INTEGER PRIMARY KEY)",
            """CREATE TABLE IF NOT EXISTS tariffs(code TEXT PRIMARY KEY,name TEXT,price INTEGER,
                duration_days INTEGER,device_limit INTEGER,traffic_limit_bytes INTEGER,server_access TEXT,is_active INTEGER)""",
            """CREATE TABLE IF NOT EXISTS subscriptions(id INTEGER PRIMARY KEY,telegram_id INTEGER REFERENCES users(telegram_id),
                tariff_code TEXT REFERENCES tariffs(code),status TEXT,started_at TEXT,expires_at TEXT,created_at TEXT,updated_at TEXT)""",
            "CREATE UNIQUE INDEX IF NOT EXISTS one_active ON subscriptions(telegram_id) WHERE status='active'",
            """CREATE TABLE IF NOT EXISTS subscription_periods(id INTEGER PRIMARY KEY,subscription_id INTEGER REFERENCES subscriptions(id),
                starts_at TEXT,ends_at TEXT,traffic_limit_bytes INTEGER,created_at TEXT,UNIQUE(subscription_id,starts_at))""",
            "CREATE TABLE IF NOT EXISTS service_maintenance(id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL)",
        ):
            await c.execute(sql)
        await c.execute("INSERT OR IGNORE INTO service_maintenance VALUES(1,0)")
        # Synthetic immutable quotes, not real commercial prices.
        await c.executemany("INSERT OR IGNORE INTO tariffs VALUES(?,?,?,?,?,?,?,1)",[
            ("STANDARD","STANDARD",30000,30,3,None,"extended"),
            ("PREMIUM","PREMIUM",150000,30,5,None,"all"),
        ])
        await c.execute("INSERT OR IGNORE INTO users VALUES(?)",(uid,))
        await c.commit()
    await stars.init(connect=connect)


async def dashboard(uid):
    await prepare(uid)
    async with connect() as c:
        cur=await c.execute("""SELECT tariff_code,expires_at FROM subscriptions
            WHERE telegram_id=? AND status='active' AND expires_at>?""",(uid,db.get_current_time()))
        sub=await cur.fetchone()
        cur=await c.execute("""SELECT state,COUNT(*),COALESCE(SUM(amount),0) FROM stars_payments
            WHERE telegram_id=? GROUP BY state""",(uid,))
        counts={state:(n,amount) for state,n,amount in await cur.fetchall()}
    return sub,counts


async def order(uid,plan):
    await prepare(uid)
    payload,price=await stars.create_order(uid,plan,connect=connect)
    return stars.decode(payload),price


async def cancel(uid,token):
    await prepare(uid)
    async with connect() as c:
        cur=await c.execute("UPDATE stars_orders SET state='cancelled' WHERE token=? AND telegram_id=? AND state='pending'",(token,uid))
        await c.commit()
        return cur.rowcount==1


async def simulate_payment(uid,token):
    if not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{32}",token):
        raise ValueError("Демо-счёт не найден.")
    await prepare(uid)
    async with connect() as c:
        row=await stars._one(c,"SELECT amount,state FROM stars_orders WHERE token=? AND telegram_id=?",(token,uid))
        existing=await stars._one(c,"SELECT 1 FROM stars_payments WHERE charge=? AND telegram_id=?",("demo-charge-"+token,uid))
    if not row:
        raise ValueError("Демо-счёт не найден. Открой новый.")
    amount,state=row
    payload=stars.PAYLOAD_PREFIX+token
    if not existing:
        if not await stars.approve(uid,payload,amount,"XTR","demo-checkout-"+token,connect=connect):
            # A second callback can race the first through completion.
            async with connect() as c:
                found=await stars._one(c,"SELECT 1 FROM stars_payments WHERE charge=? AND telegram_id=?",("demo-charge-"+token,uid))
            if not found:
                raise ValueError("Демо-счёт устарел или отменён. Открой новый.")
    return await stars.receive(uid,payload,amount,"XTR","demo-charge-"+token,connect=connect)


async def history(uid):
    await prepare(uid)
    return await stars.history(uid,connect=connect)


async def receipt(uid,receipt_id):
    await prepare(uid)
    if not isinstance(receipt_id,str) or not re.fullmatch(r"[a-f0-9]{32}",receipt_id):
        return None
    async with connect() as c:
        return await stars._one(c,"SELECT amount,state FROM stars_payments WHERE id=? AND telegram_id=? AND charge LIKE 'demo-charge-%'",(receipt_id,uid))


async def simulate_refund(uid,receipt_id):
    if not await receipt(uid,receipt_id):
        raise ValueError("Демо-операция не найдена.")
    async with connect() as c:
        row=await stars._one(c,"SELECT charge,state FROM stars_payments WHERE id=? AND telegram_id=?",(receipt_id,uid))
    if row[1] in ("refunded","refunded_review"):
        return row[1]
    if row[1]!="refund_pending":
        try:
            await stars.begin_refund(uid,receipt_id,connect=connect)
        except ValueError:
            # Race: only resume our own simulated refund, never call external APIs.
            async with connect() as c:
                state=await stars._one(c,"SELECT state FROM stars_payments WHERE id=? AND telegram_id=?",(receipt_id,uid))
            if not state or state[0] not in ("refund_pending","refunded","refunded_review"):
                raise
    return await stars.finish_refund(uid,row[0],connect=connect)


async def reset(uid):
    """Explicit demo only; never delete the file or touch production data."""
    await prepare(uid)
    async with connect() as c:
        await c.execute("BEGIN IMMEDIATE")
        await c.execute("DELETE FROM stars_payments WHERE telegram_id=?",(uid,))
        await c.execute("DELETE FROM stars_orders WHERE telegram_id=?",(uid,))
        await c.execute("DELETE FROM subscription_periods WHERE subscription_id IN (SELECT id FROM subscriptions WHERE telegram_id=?)",(uid,))
        await c.execute("DELETE FROM subscriptions WHERE telegram_id=?",(uid,))
        await c.commit()
