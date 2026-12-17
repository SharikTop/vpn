"""Production Stars with separate owner pilot and public-sale gates. Default OFF.

Ledger is the actual NordKey database; demo uses a different explicit connection.
Settlement of confirmed charges/refunds remains available when new sales are off.
"""
import asyncio
import os
import logging
from datetime import datetime, timezone
from database import db
from services import stars, security, commerce_docs

log=logging.getLogger(__name__)
PREFIX=stars.LIVE_PREFIX
MAX_PAGES=10
_reconcile_lock=asyncio.Lock()


def flag(name):
    return os.getenv(name,"false").strip().lower() in {"1","true","yes"}


def configured():
    return flag("NORDKEY_STARS_LIVE_PILOT")


def public_configured():
    return flag("NORDKEY_STARS_PUBLIC_ENABLED")


async def init():
    await stars.init()
    async with db.db_connection() as c:
        await c.execute("""CREATE TABLE IF NOT EXISTS stars_live_check (
            id INTEGER PRIMARY KEY CHECK(id=1), checked_at TEXT NOT NULL,
            complete INTEGER NOT NULL, issues INTEGER NOT NULL)""")
        await c.commit()


async def scan_state():
    async with db.db_connection() as c:
        # Handles tests/older install where startup hasn't run.
        if not await stars._one(c,"SELECT 1 FROM sqlite_master WHERE name='stars_live_check'"):
            return None
        return await stars._one(c,"SELECT checked_at,complete,issues FROM stars_live_check WHERE id=1")


async def base_reason(vpn):
    if not flag("NORDKEY_STARS_LEGAL_CONFIRMED"):
        return "Не подтверждены юридические условия и чеки."
    if flag("ADMIN_TEST_CREDIT_ENABLED"):
        return "Сначала отключи тестовые финансовые операции."
    if flag("XUI_CHECK_ONLY") or not vpn:
        return "VPN не готов к выдаче доступа."
    health=vpn.health.get("primary")
    now=datetime.now(timezone.utc)
    if not health or not health.ok or health.xray_state in {"stop","error"} or not 0 <= (now-health.checked_at).total_seconds() <= 600:
        return "Нет свежего успешного замера основной панели."
    state=await scan_state()
    if not state or not state[1] or state[2] or not 0 <= (now-datetime.fromisoformat(state[0])).total_seconds() <= 600:
        return "Нужна успешная сверка Stars: /admin_stars_reconcile."
    return None


async def pilot_reason(uid,vpn):
    if not configured():
        return "Пилот выключен."
    if not security.is_owner(uid):
        return "Пилот только для владельца."
    return await base_reason(vpn)


async def pilot_refunded():
    async with db.db_connection() as c:
        if not await stars._one(c,"SELECT 1 FROM sqlite_master WHERE name='stars_payments'"):
            return False
        return bool(await stars._one(c,"""SELECT 1 FROM stars_payments p
            JOIN stars_orders o ON o.token=p.order_token WHERE p.telegram_id=?
            AND p.state='refunded' AND p.subscription_id IS NOT NULL AND o.terms_digest IS NULL LIMIT 1""",(security.configured_owner(),)))


async def public_reason(vpn):
    if not public_configured():
        return "Публичные платежи выключены."
    if not commerce_docs.load():
        return "Не опубликованы утверждённые условия продажи и политика конфиденциальности."
    if not await pilot_refunded():
        return "Не подтверждён реальный возврат пилотного платежа."
    return await base_reason(vpn)


async def create(uid,plan,documents=None):
    return await stars.create_order(uid,plan,prefix=PREFIX,documents=documents)


async def order_details(uid,payload):
    token=stars.decode(payload,PREFIX)
    if not token:
        return None
    async with db.db_connection() as c:
        return await stars._one(c,"SELECT tariff_code,terms_digest FROM stars_orders WHERE token=? AND telegram_id=?",(token,uid))


async def approve(uid,payload,amount,currency,checkout_id,terms_digest=None):
    return await stars.approve(uid,payload,amount,currency,checkout_id,prefix=PREFIX,terms_digest=terms_digest)


async def recent_transactions():
    async with db.db_connection() as c:
        return await (await c.execute("""SELECT p.id,p.telegram_id,p.amount,p.state,p.created_at,o.tariff_code
            FROM stars_payments p LEFT JOIN stars_orders o ON o.token=p.order_token
            ORDER BY p.rowid DESC LIMIT 15""")).fetchall()


async def receive(uid,payload,amount,currency,charge,recurring=False,*,allow_grant=True):
    return await stars.receive(uid,payload,amount,currency,charge,recurring,prefix=PREFIX,allow_grant=allow_grant)


async def has_activity():
    async with db.db_connection() as c:
        return bool(await stars._one(c,"SELECT 1 FROM stars_orders LIMIT 1") or
                    await stars._one(c,"SELECT 1 FROM stars_payments LIMIT 1"))


async def receipt_info(receipt):
    async with db.db_connection() as c:
        return await stars._one(c,"SELECT telegram_id,amount,state FROM stars_payments WHERE id=?",(receipt,))


async def refund(bot,receipt):
    info=await receipt_info(receipt)
    if not info:
        raise ValueError("Операция не найдена.")
    uid,amount,state=info
    charge=await stars.begin_refund(uid,receipt,strict_latest=True)
    # Reserve before network; no blind retry on timeout or a lost response.
    try:
        if not await bot.refund_star_payment(user_id=uid,telegram_payment_charge_id=charge):
            return uid,"refund_pending"
    except Exception:
        log.warning("Результат возврата Stars неизвестен; требуется сверка.")
        return uid,"refund_pending"
    result=await stars.finish_refund(uid,charge,amount)
    return uid,result or "refund_pending"


async def totals():
    async with db.db_connection() as c:
        if not await stars._one(c,"SELECT 1 FROM sqlite_master WHERE name='stars_payments'"):
            return []
    return await stars.totals()


async def history(uid):
    async with db.db_connection() as c:
        if not await stars._one(c,"SELECT 1 FROM sqlite_master WHERE name='stars_payments'"):
            return []
    return await stars.history(uid)


async def _save_scan(complete,issues):
    async with db.db_connection() as c:
        await c.execute("""INSERT INTO stars_live_check VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at,complete=excluded.complete,issues=excluded.issues""",
            (db.get_current_time(),int(complete),issues))
        await c.commit()


async def reconcile(bot):
    """Fetch bounded full transaction history; never claim complete if page cap hit.

    Incoming invoice payments share the successful_payment charge ID; outgoing
    refunds share the original ID. Process known refunds before granting missed
    incoming events to avoid temporarily granting already refunded access.
    """
    async with _reconcile_lock:
        rows=[]
        complete=False
        issues=0
        try:
            for page in range(MAX_PAGES):
                result=await bot.get_star_transactions(offset=page*100,limit=100,request_timeout=15)
                batch=result.transactions
                rows.extend(batch)
                if len(batch)<100:
                    complete=True
                    break
            refunds={}
            for t in rows:
                partner=getattr(t,"receiver",None)
                if getattr(partner,"type",None)=="user":
                    refunds[(t.id,partner.user.id)]=t
            for t in rows:
                partner=getattr(t,"source",None)
                if getattr(partner,"type",None)!="user":
                    continue
                payload=getattr(partner,"invoice_payload",None)
                uid=partner.user.id
                if not stars.decode(payload,PREFIX):
                    # An optional API payload can be absent even on an already
                    # recorded payment. Do not ignore unexplained invoices.
                    if getattr(partner,"transaction_type",None)=="invoice_payment":
                        async with db.db_connection() as c:
                            known=await stars._one(c,"SELECT 1 FROM stars_payments WHERE charge=? AND telegram_id=?",(t.id,uid))
                        if not known:
                            issues+=1
                    continue
                if getattr(t,"nanostar_amount",0) or type(t.amount) is not int or t.amount<=0:
                    issues+=1
                    continue
                tx_type=getattr(partner,"transaction_type",None)
                if tx_type not in (None,"invoice_payment"):
                    issues+=1
                    continue
                try:
                    await receive(uid,payload,t.amount,"XTR",t.id,
                                  bool(getattr(partner,"subscription_period",None)),
                                  allow_grant=(t.id,uid) not in refunds)
                except Exception:
                    issues+=1
            for (charge,uid),t in refunds.items():
                async with db.db_connection() as c:
                    known=await stars._one(c,"SELECT amount FROM stars_payments WHERE charge=? AND telegram_id=?",(charge,uid))
                if not known:
                    continue
                if getattr(t,"nanostar_amount",0) or abs(t.amount)!=known[0]:
                    issues+=1
                    continue
                if not await stars.finish_refund(uid,charge,known[0]):
                    issues+=1
            async with db.db_connection() as c:
                pending=await stars._one(c,"SELECT COUNT(*) FROM stars_payments WHERE state IN ('needs_refund','refund_pending','refunded_review')")
            issues+=pending[0]
        except Exception:
            log.warning("Сверка Stars завершилась ошибкой.")
            issues+=1
            complete=False
        await _save_scan(complete,issues)
        from services import monitoring
        try:
            await monitoring.record_payment_check(complete,issues)
        except Exception:
            log.warning("Не удалось записать состояние мониторинга Stars.")
        return complete,issues


async def worker(bot):
    while True:
        try:
            if configured() or public_configured() or await has_activity():
                await reconcile(bot)
        except Exception:
            log.warning("Ошибка фоновой сверки Stars.")
        await asyncio.sleep(120)
