"""XTR payment ledger for live Stars and isolated test flows.

Used by the standalone Telegram TEST bot or by the owner-only demo with an
explicit independent SQLite connection. No ruble wallet or real VPN calls.
All grants and receipts are committed in the same SQLite transaction.
"""
import re
import uuid
from types import MappingProxyType
from datetime import datetime, timedelta
from database import db

# Owner-approved prices, in integer XTR for exactly 30 days.
# Production checkout is separately gated.
STARS_PRICES = MappingProxyType({"STANDARD": 200, "PREMIUM": 1000})
PAYLOAD_PREFIX = "nk_stars_test_"
LIVE_PREFIX = "nk_stars_live_"


async def init(*, connect=None):
    async with (connect or db.db_connection)() as c:
        await c.executescript("""
        CREATE TABLE IF NOT EXISTS stars_orders (
            token TEXT PRIMARY KEY,
            telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
            tariff_code TEXT NOT NULL REFERENCES tariffs(code),
            amount INTEGER NOT NULL CHECK(amount>0),
            quote TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','approved','completed','cancelled')),
            expires_at TEXT NOT NULL,
            checkout_id TEXT UNIQUE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS stars_one_open ON stars_orders(telegram_id)
            WHERE state IN ('pending','approved');
        CREATE TABLE IF NOT EXISTS stars_payments (
            id TEXT PRIMARY KEY,
            charge TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK(amount>0),
            currency TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('granted','needs_refund','refund_pending','refunded','refunded_review')),
            order_token TEXT REFERENCES stars_orders(token),
            subscription_id INTEGER,
            period_id INTEGER,
            period_start TEXT,
            period_end TEXT,
            extension INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """)
        await c.execute("BEGIN IMMEDIATE")
        await c.execute("""CREATE TABLE IF NOT EXISTS stars_terms_versions (
            digest TEXT PRIMARY KEY, terms_text TEXT NOT NULL, privacy_text TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        async with c.execute("PRAGMA table_info(stars_orders)") as cur:
            columns={r[1] for r in await cur.fetchall()}
        if "terms_digest" not in columns:
            await c.execute("ALTER TABLE stars_orders ADD COLUMN terms_digest TEXT REFERENCES stars_terms_versions(digest)")
        if "accepted_at" not in columns:
            await c.execute("ALTER TABLE stars_orders ADD COLUMN accepted_at TEXT")
        # Cancel obsolete unpaid test/demo offers; historical completed charges
        # and amounts are immutable. A late successful Telegram TEST payment
        # for a cancelled order is recorded as needs_refund, not silently lost.
        pairs = tuple(STARS_PRICES.items())
        valid = " OR ".join("(tariff_code=? AND amount=?)" for _ in pairs)
        await c.execute(
            "UPDATE stars_orders SET state='cancelled' WHERE state IN ('pending','approved') AND NOT ("+valid+")",
            tuple(value for pair in pairs for value in pair),
        )
        await c.commit()


async def _one(c, sql, args=()):
    async with c.execute(sql,args) as cur:
        return await cur.fetchone()


def decode(payload, prefix=PAYLOAD_PREFIX):
    if isinstance(payload,str) and re.fullmatch(re.escape(prefix)+r"[0-9a-f]{32}",payload):
        return payload[len(prefix):]
    return None


async def create_order(uid, plan, *, connect=None, prefix=PAYLOAD_PREFIX, documents=None):
    if plan not in STARS_PRICES:
        raise ValueError("Недоступный тестовый тариф.")
    now=db.get_current_time()
    async with (connect or db.db_connection)() as c:
        await c.execute("BEGIN IMMEDIATE")
        if await db.maintenance_enabled(c):
            raise ValueError("Техработы.")
        if await _one(c,"SELECT 1 FROM stars_payments WHERE telegram_id=? AND state IN ('needs_refund','refund_pending','refunded_review')",(uid,)):
            raise ValueError("Сначала необходимо проверить незавершённый платёж или возврат.")
        await c.execute("UPDATE stars_orders SET state='cancelled' WHERE telegram_id=? AND state IN ('pending','approved') AND expires_at<=?",(uid,now))
        if await _one(c,"SELECT 1 FROM stars_orders WHERE telegram_id=? AND state='approved'",(uid,)):
            raise ValueError("Ожидается результат предыдущей оплаты.")
        quote=await db._purchase_quote(c,uid,plan,now)
        if quote["tariff"]["duration_days"]!=30:
            raise ValueError("Тест доступен только для периода 30 дней.")
        encoded=db._encode_quote(quote)
        price=STARS_PRICES[plan]
        await c.execute("UPDATE stars_orders SET state='cancelled' WHERE telegram_id=? AND state='pending'",(uid,))
        token=uuid.uuid4().hex
        expires=(datetime.fromisoformat(now)+timedelta(minutes=10)).isoformat(timespec="seconds")
        digest=None
        if documents is not None:
            from services.commerce_docs import digest_for
            if prefix!=LIVE_PREFIX or documents.digest!=digest_for(documents.terms,documents.privacy):
                raise ValueError("Некорректная версия документов.")
            digest=documents.digest
            await c.execute("INSERT OR IGNORE INTO stars_terms_versions VALUES(?,?,?,?)",
                (digest,documents.terms,documents.privacy,now))
        await c.execute("""INSERT INTO stars_orders(token,telegram_id,tariff_code,amount,quote,state,expires_at,checkout_id,terms_digest,accepted_at)
            VALUES (?,?,?,?,?,'pending',?,NULL,?,?)""",(token,uid,plan,price,encoded,expires,digest,now if digest else None))
        await c.commit()
    return prefix+token,price


async def approve(uid,payload,amount,currency,checkout_id, *, connect=None, prefix=PAYLOAD_PREFIX, terms_digest=None):
    token=decode(payload,prefix)
    if not token or currency!="XTR" or type(amount) is not int or amount<=0 or not checkout_id:
        return False
    now=db.get_current_time()
    async with (connect or db.db_connection)() as c:
        await c.execute("BEGIN IMMEDIATE")
        row=await _one(c,"SELECT telegram_id,tariff_code,amount,quote,state,expires_at,checkout_id,terms_digest,accepted_at FROM stars_orders WHERE token=?",(token,))
        if not row or row[0]!=uid or row[2]!=amount or row[5]<=now or STARS_PRICES.get(row[1])!=amount or row[7]!=terms_digest or (terms_digest and not row[8]):
            return False
        if await db.maintenance_enabled(c):
            return False
        if await _one(c,"SELECT 1 FROM stars_payments WHERE telegram_id=? AND state IN ('needs_refund','refund_pending','refunded_review')",(uid,)):
            return False
        if row[4]=="approved":
            return row[6]==checkout_id
        if row[4]!="pending":
            return False
        try:
            quote=await db._purchase_quote(c,uid,row[1],now)
        except ValueError:
            return False
        if db._encode_quote(quote)!=row[3] or STARS_PRICES.get(row[1])!=amount:
            return False
        expires=(datetime.fromisoformat(now)+timedelta(minutes=30)).isoformat(timespec="seconds")
        await c.execute("UPDATE stars_orders SET state='approved',checkout_id=?,expires_at=? WHERE token=?",(checkout_id,expires,token))
        await c.commit()
        return True


async def receive(uid,payload,amount,currency,charge,recurring=False, *, connect=None, prefix=PAYLOAD_PREFIX, allow_grant=True):
    """Call only for an authenticated Telegram successful_payment update."""
    if type(amount) is not int or amount<=0 or currency!="XTR" or not isinstance(charge,str) or not charge or len(charge)>512:
        raise ValueError("Unexpected payment")
    now=db.get_current_time()
    token=decode(payload,prefix)
    async with (connect or db.db_connection)() as c:
        await c.execute("BEGIN IMMEDIATE")
        c.row_factory=None
        prior=await _one(c,"SELECT id,telegram_id,payload,amount,currency,state,period_end FROM stars_payments WHERE charge=?",(charge,))
        if prior:
            if tuple(prior[1:5])!=(uid,payload,amount,currency):
                raise ValueError("Charge identity mismatch")
            return {"id":prior[0],"state":prior[5],"end":prior[6],"duplicate":True}
        row=await _one(c,"SELECT telegram_id,tariff_code,amount,quote,state,expires_at,terms_digest FROM stars_orders WHERE token=?",(token,))
        quote=None
        blocked=await _one(c,"SELECT 1 FROM stars_payments WHERE telegram_id=? AND state IN ('needs_refund','refund_pending','refunded_review')",(uid,))
        if allow_grant and not blocked and row and row[0]==uid and row[2]==amount and row[4]=="approved" and row[5]>now and not recurring and not await db.maintenance_enabled(c):
            try:
                candidate=await db._purchase_quote(c,uid,row[1],now)
                if db._encode_quote(candidate)==row[3] and STARS_PRICES.get(row[1])==amount:
                    quote=candidate
            except ValueError:
                pass
        receipt=uuid.uuid4().hex
        sub=period=start=end=None
        extension=False
        state="needs_refund"
        credits=[]
        if quote is not None:
            plan=row[1]; tariff=quote["tariff"]; active=quote["active"]
            # Clear stale active row to respect the core unique index.
            await c.execute("UPDATE subscriptions SET status='expired',updated_at=? WHERE telegram_id=? AND status='active' AND expires_at<=?",(now,uid,now))
            if active and active[1]=="START":
                await c.execute("UPDATE subscriptions SET status='cancelled',updated_at=? WHERE id=?",(now,active[0]))
                active=None
            extension=bool(active)
            start=active[2] if active else now
            if prefix==LIVE_PREFIX and row[6]:
                from services import growth
                credits=await growth.select_credit(c,uid)
            end=db.get_datetime_after_days(30+sum(days for _,days in credits),start)
            if active:
                sub=active[0]
                await c.execute("UPDATE subscriptions SET expires_at=?,updated_at=? WHERE id=?",(end,now,sub))
            else:
                cur=await c.execute("""INSERT INTO subscriptions(telegram_id,tariff_code,status,started_at,expires_at,created_at,updated_at)
                    VALUES (?,?,'active',?,?,?,?)""",(uid,plan,start,end,now,now))
                sub=cur.lastrowid
            cur=await c.execute("""INSERT INTO subscription_periods(subscription_id,starts_at,ends_at,traffic_limit_bytes,created_at)
                VALUES (?,?,?,?,?)""",(sub,start,end,tariff["traffic_limit_bytes"],now))
            period=cur.lastrowid
            state="granted"
            await c.execute("UPDATE stars_orders SET state='completed' WHERE token=?",(token,))
        elif row and row[0]==uid and row[4]=="approved":
            await c.execute("UPDATE stars_orders SET state='cancelled' WHERE token=?",(token,))
        await c.execute("""INSERT INTO stars_payments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (receipt,charge,payload,uid,amount,currency,state,token if row else None,sub,period,start,end,int(extension),now))
        if credits:
            await growth.apply_credit(c,credits,receipt)
        await c.commit()
        return {"id":receipt,"state":state,"end":end,"duplicate":False,"bonus_days":sum(days for _,days in credits)}


async def history(uid, *, connect=None):
    async with (connect or db.db_connection)() as c:
        async with c.execute("""SELECT id,amount,state,created_at,period_end FROM stars_payments
            WHERE telegram_id=? ORDER BY rowid DESC LIMIT 10""",(uid,)) as cur:
            return await cur.fetchall()


async def totals(*, connect=None):
    async with (connect or db.db_connection)() as c:
        async with c.execute("SELECT state,COUNT(*),SUM(amount) FROM stars_payments GROUP BY state") as cur:
            return await cur.fetchall()


async def begin_refund(uid, receipt, *, connect=None, strict_latest=False):
    """Reserve refund before external call. Ambiguous results are NOT retried automatically."""
    async with (connect or db.db_connection)() as c:
        await c.execute("BEGIN IMMEDIATE")
        row=await _one(c,"SELECT charge,state,subscription_id,period_id,period_start,period_end FROM stars_payments WHERE id=? AND telegram_id=?",(receipt,uid))
        if not row or row[1] not in ("granted","needs_refund"):
            raise ValueError("Возврат недоступен или уже начат.")
        if strict_latest and row[1]=="granted":
            current=await _one(c,"SELECT expires_at,status FROM subscriptions WHERE id=? AND telegram_id=?",(row[2],uid))
            matched=await _one(c,"SELECT 1 FROM subscription_periods WHERE id=? AND subscription_id=? AND starts_at=? AND ends_at=?",(row[3],row[2],row[4],row[5]))
            if not current or current[0]!=row[5] or not matched:
                raise ValueError("Есть другие периоды или изменения подписки. Нужна ручная сверка до возврата.")
        if strict_latest and await _one(c,"SELECT 1 FROM stars_orders WHERE telegram_id=? AND state='approved'",(uid,)):
            raise ValueError("Сначала дождись результата текущего счёта.")
        await c.execute("UPDATE stars_payments SET state='refund_pending' WHERE id=?",(receipt,))
        await c.commit()
        return row[0]


async def finish_refund(uid,charge,amount=None,payload=None, *, connect=None):
    """On confirmed Telegram refund only; revoke just the latest matching test period."""
    async with (connect or db.db_connection)() as c:
        await c.execute("BEGIN IMMEDIATE")
        row=await _one(c,"""SELECT id,state,subscription_id,period_id,period_start,period_end,extension,amount,payload
            FROM stars_payments WHERE charge=? AND telegram_id=?""",(charge,uid))
        if not row or (amount is not None and row[7]!=amount) or (payload is not None and row[8]!=payload):
            return None
        receipt,state,sub,period,start,end,extension,_,_=row
        if state in ("refunded","refunded_review"):
            return state
        outcome="refunded"
        if sub is not None:
            current=await _one(c,"SELECT expires_at,status FROM subscriptions WHERE id=? AND telegram_id=?",(sub,uid))
            matched=await _one(c,"SELECT 1 FROM subscription_periods WHERE id=? AND subscription_id=? AND starts_at=? AND ends_at=?",(period,sub,start,end))
            if current and current[0]==end and matched:
                await c.execute("DELETE FROM subscription_periods WHERE id=?",(period,))
                now=db.get_current_time()
                if extension:
                    status="active" if start>now and current[1]=="active" else "expired" if current[1]!="cancelled" else "cancelled"
                    await c.execute("UPDATE subscriptions SET expires_at=?,status=?,updated_at=? WHERE id=?",(start,status,now,sub))
                else:
                    await c.execute("UPDATE subscriptions SET status='cancelled',updated_at=? WHERE id=?",(now,sub))
            else:
                outcome="refunded_review"
        await c.execute("UPDATE stars_payments SET state=? WHERE id=?",(outcome,receipt))
        if connect is None:
            from services import growth
            await growth.on_refund(c,receipt,outcome)
        await c.commit()
        return outcome
