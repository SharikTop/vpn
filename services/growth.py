"""Public Stars analytics and delayed, non-cash referral credits."""
import asyncio
import logging
from datetime import datetime
from database import db
from services import stars, stars_live, security

log = logging.getLogger(__name__)
BONUS_DAYS = 3
HOLD_DAYS = 21
MAX_REDEEM = 30


def enabled():
    return stars_live.flag("NORDKEY_REFERRALS_ENABLED")


async def init():
    async with db.db_connection() as c:
        await c.executescript("""
        CREATE TABLE IF NOT EXISTS stars_referral_rewards (
            invited_id INTEGER PRIMARY KEY REFERENCES referral_invites(invited_id),
            inviter_id INTEGER NOT NULL REFERENCES users(telegram_id),
            source_receipt TEXT NOT NULL UNIQUE REFERENCES stars_payments(id),
            state TEXT NOT NULL CHECK(state IN ('available','used','revoked','review')),
            days INTEGER NOT NULL CHECK(days=3),
            earned_at TEXT NOT NULL,
            applied_receipt TEXT REFERENCES stars_payments(id)
        );
        CREATE INDEX IF NOT EXISTS idx_stars_rewards_owner ON stars_referral_rewards(inviter_id,state);
        CREATE TABLE IF NOT EXISTS growth_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        if enabled():
            await c.execute("INSERT OR IGNORE INTO growth_settings VALUES('referrals_started',?)",(db.get_current_time(),))
        await c.commit()


async def _exists(c):
    return bool(await stars._one(c,"SELECT 1 FROM sqlite_master WHERE name='stars_referral_rewards'"))


async def award():
    if not enabled() or not stars_live.public_configured():
        return 0
    now=db.get_current_time()
    cutoff=db.get_datetime_after_days(-HOLD_DAYS,now)
    owner=security.configured_owner()
    async with db.db_connection() as c:
        await c.execute("BEGIN IMMEDIATE")
        scan=await stars._one(c,"SELECT checked_at,complete,issues FROM stars_live_check WHERE id=1")
        if not scan or not scan[1] or scan[2] or not 0 <= (datetime.fromisoformat(now)-datetime.fromisoformat(scan[0])).total_seconds() <= 300:
            return 0
        start=await stars._one(c,"SELECT value FROM growth_settings WHERE key='referrals_started'")
        if not start:
            return 0
        # First eligible, non-refunded public purchase only. No owner/pilot,
        # no synthetic balance or promo purchases, no retroactive marketing.
        rows=await (await c.execute("""
            SELECT r.invited_id,r.inviter_id,p.id,p.created_at
            FROM referral_invites r JOIN stars_payments p ON p.telegram_id=r.invited_id
            JOIN stars_orders o ON o.token=p.order_token
            WHERE r.awarded_at IS NULL AND r.inviter_id<>? AND r.invited_id<>?
              AND p.state='granted' AND p.payload GLOB 'nk_stars_live_*'
              AND o.terms_digest IS NOT NULL AND p.created_at>=? AND p.created_at<=?
              AND NOT EXISTS(SELECT 1 FROM stars_referral_rewards b WHERE b.invited_id=r.invited_id)
              AND NOT EXISTS(SELECT 1 FROM stars_payments earlier JOIN stars_orders eo ON eo.token=earlier.order_token
                WHERE earlier.telegram_id=p.telegram_id AND earlier.state='granted' AND eo.terms_digest IS NOT NULL
                  AND (earlier.created_at<p.created_at OR (earlier.created_at=p.created_at AND earlier.rowid<p.rowid)))
            ORDER BY p.created_at,p.rowid LIMIT 100
        """,(owner,owner,start[0],cutoff))).fetchall()
        for invited,inviter,receipt,created in rows:
            await c.execute("INSERT INTO stars_referral_rewards VALUES(?,?,?,'available',?,?,NULL)",
                            (invited,inviter,receipt,BONUS_DAYS,now))
            # Existing durable notification trigger.
            await c.execute("UPDATE referral_invites SET qualified_at=?,awarded_at=?,reward_days=? WHERE invited_id=?",
                            (created,now,BONUS_DAYS,invited))
        await c.commit()
        return len(rows)


async def select_credit(c,uid):
    if not await _exists(c):
        return []
    return await (await c.execute("""SELECT b.invited_id,b.days FROM stars_referral_rewards b
        JOIN stars_payments p ON p.id=b.source_receipt
        WHERE b.inviter_id=? AND b.state='available' AND p.state='granted'
        ORDER BY b.earned_at,b.invited_id LIMIT ?""",(uid,MAX_REDEEM//BONUS_DAYS))).fetchall()


async def apply_credit(c,credits,receipt):
    for invited,_ in credits:
        await c.execute("UPDATE stars_referral_rewards SET state='used',applied_receipt=? WHERE invited_id=? AND state='available'",(receipt,invited))


async def on_refund(c,receipt,outcome):
    if not await _exists(c):
        return
    # If the buyer's own refunded subscription included credit and access
    # was actually removed, restore only credit backed by an unrefunded sale.
    if outcome=="refunded":
        await c.execute("""UPDATE stars_referral_rewards SET
            state=CASE WHEN (SELECT state FROM stars_payments WHERE id=source_receipt)='granted'
                       THEN 'available' ELSE 'revoked' END, applied_receipt=NULL
            WHERE applied_receipt=? AND state='used'""",(receipt,))
    else:
        await c.execute("UPDATE stars_referral_rewards SET state='review' WHERE applied_receipt=? AND state='used'",(receipt,))
    # Once consumed, do not silently shorten a different user's subscription.
    await c.execute("""UPDATE stars_referral_rewards SET
        state=CASE WHEN state='available' THEN 'revoked' ELSE 'review' END
        WHERE source_receipt=? AND state IN ('available','used')""",(receipt,))


async def balance(uid):
    async with db.db_connection() as c:
        if not await _exists(c):
            return 0,0,0
        row=await stars._one(c,"""SELECT COALESCE(SUM(CASE WHEN b.state='available' AND p.state='granted' THEN days ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN b.state='used' THEN days ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN b.state IN ('review','revoked') THEN days ELSE 0 END),0)
            FROM stars_referral_rewards b JOIN stars_payments p ON p.id=b.source_receipt WHERE inviter_id=?""",(uid,))
        return tuple(row)


async def counts():
    async with db.db_connection() as c:
        if not await _exists(c):
            return {}
        return dict(await (await c.execute("SELECT state,COUNT(*) FROM stars_referral_rewards GROUP BY state")).fetchall())


async def review_rows():
    async with db.db_connection() as c:
        if not await _exists(c):
            return []
        return await (await c.execute("""SELECT inviter_id,invited_id,source_receipt,applied_receipt
            FROM stars_referral_rewards WHERE state='review' ORDER BY earned_at DESC LIMIT 10""")).fetchall()


async def analytics(period="30"):
    if period not in {"7","30","all"}:
        raise ValueError("Период: 7, 30, all.")
    now=db.get_current_time()
    since=db.get_datetime_after_days(-int(period),now) if period!="all" else "0000"
    async with db.db_connection() as c:
        await c.execute("BEGIN")
        rows=await (await c.execute("""SELECT p.state,COUNT(*),COALESCE(SUM(p.amount),0)
            FROM stars_payments p JOIN stars_orders o ON o.token=p.order_token
            WHERE o.terms_digest IS NOT NULL AND p.created_at BETWEEN ? AND ? GROUP BY p.state""",(since,now))).fetchall()
        paid=await stars._one(c,"""SELECT COUNT(DISTINCT p.telegram_id),COALESCE(SUM(p.extension),0)
            FROM stars_payments p JOIN stars_orders o ON o.token=p.order_token
            WHERE o.terms_digest IS NOT NULL AND p.state='granted' AND p.created_at BETWEEN ? AND ?""",(since,now))
        tiers=await (await c.execute("""SELECT o.tariff_code,COUNT(*),SUM(p.amount)
            FROM stars_payments p JOIN stars_orders o ON o.token=p.order_token
            WHERE o.terms_digest IS NOT NULL AND p.state='granted' AND p.created_at BETWEEN ? AND ? GROUP BY o.tariff_code""",(since,now))).fetchall()
        return {"states":{state:(n,amt) for state,n,amt in rows},"buyers":paid[0],"renewals":paid[1],"tiers":tiers}


async def worker():
    while True:
        try:
            await award()
        except Exception:
            log.warning("Не удалось обновить реферальные бонусы.")
        await asyncio.sleep(120)
