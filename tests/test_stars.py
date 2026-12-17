import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from database import db
from services import stars
import stars_sandbox as sandbox


class StarsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(tmp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        await stars.init()
        await db.register_user(123,None,None)
        await db.register_user(456,None,None)

    async def order(self,plan="STANDARD",qid="checkout"):
        payload,amount=await stars.create_order(123,plan)
        self.assertTrue(await stars.approve(123,payload,amount,"XTR",qid))
        return payload,amount

    async def test_exact_once_concurrent_and_wallet_unchanged(self):
        payload,amount=await self.order()
        results=await asyncio.gather(*(stars.receive(123,payload,amount,"XTR","charge") for _ in range(8)))
        self.assertEqual(sum(not x["duplicate"] for x in results),1)
        self.assertEqual(len({x["id"] for x in results}),1)
        self.assertEqual((await db.get_active_subscription(123))["tariff_code"],"STANDARD")
        self.assertEqual(await db.get_balance(123),0)
        async with db.db_connection() as c:
            self.assertEqual((await (await c.execute("SELECT COUNT(*) FROM subscription_periods")).fetchone())[0],1)
            self.assertEqual((await (await c.execute("SELECT COUNT(*) FROM transactions")).fetchone())[0],0)
        self.assertEqual((await stars.totals())[0],("granted",1,200))

    async def test_checks_and_multiple_invoices(self):
        payload,amount=await stars.create_order(123,"PREMIUM")
        for uid,price,currency in ((456,amount,"XTR"),(123,amount+1,"XTR"),(123,amount,"RUB")):
            self.assertFalse(await stars.approve(uid,payload,price,currency,"bad"))
        new,amount=await stars.create_order(123,"STANDARD")
        self.assertFalse(await stars.approve(123,payload,1000,"XTR","old"))
        self.assertTrue(await stars.approve(123,new,amount,"XTR","first"))
        self.assertTrue(await stars.approve(123,new,amount,"XTR","first"))
        self.assertFalse(await stars.approve(123,new,amount,"XTR","different"))
        with self.assertRaises(ValueError):
            await stars.create_order(123,"PREMIUM")

    async def test_unexpected_and_second_charge_do_not_grant(self):
        payload,amount=await self.order()
        result=await stars.receive(123,payload,amount,"XTR","one")
        other=await stars.receive(123,payload,amount,"XTR","two")
        self.assertEqual(other["state"],"needs_refund")
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],result["end"])
        self.assertEqual(await stars.begin_refund(123,other["id"]),"two")
        with self.assertRaises(ValueError):
            await stars.begin_refund(123,other["id"])
        self.assertEqual(await stars.finish_refund(123,"two"),"refunded")
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],result["end"])

    async def test_renewal_refund_and_start_upgrade(self):
        await db.purchase_tariff(123,"START")
        p,a=await self.order()
        first=await stars.receive(123,p,a,"XTR","first")
        current=await db.get_active_subscription(123)
        self.assertEqual(first["end"],db.get_datetime_after_days(30,current["started_at"]))
        p,a=await self.order(qid="second")
        second=await stars.receive(123,p,a,"XTR","second")
        self.assertEqual(second["end"],db.get_datetime_after_days(30,first["end"]))
        self.assertEqual(await stars.begin_refund(123,second["id"]),"second")
        self.assertEqual(await stars.finish_refund(123,"second"),"refunded")
        self.assertEqual(await stars.finish_refund(123,"second"),"refunded")
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],first["end"])
        await stars.begin_refund(123,first["id"])
        await stars.finish_refund(123,"first")
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertTrue(await db.has_used_start(123))

    async def test_stale_quote_and_failed_grant(self):
        p,a=await self.order()
        await db.purchase_tariff(123,"START")
        result=await stars.receive(123,p,a,"XTR","changed")
        self.assertEqual(result["state"],"needs_refund")
        self.assertEqual((await db.get_active_subscription(123))["tariff_code"],"START")
        self.assertEqual(await stars.finish_refund(456,"changed"),None)

    async def test_old_refund_review_no_later_period_revoke(self):
        p,a=await self.order()
        first=await stars.receive(123,p,a,"XTR","one")
        p,a=await self.order(qid="new")
        second=await stars.receive(123,p,a,"XTR","two")
        await stars.begin_refund(123,first["id"])
        self.assertEqual(await stars.finish_refund(123,"one"),"refunded_review")
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],second["end"])

    async def test_random_unknown_payment_needs_refund(self):
        result=await stars.receive(456,"unknown",7,"XTR","unknown")
        self.assertEqual(result["state"],"needs_refund")
        self.assertIsNone(await db.get_active_subscription(456))

    async def test_test_api_and_invoice_handler(self):
        self.assertEqual(sandbox.TEST_API.api_url("TOKEN","sendInvoice"),"https://api.telegram.org/botTOKEN/test/sendInvoice")
        with patch.dict(os.environ,{"NORDKEY_STARS_TEST_OWNER_ID":"123"}):
            cb=SimpleNamespace(from_user=SimpleNamespace(id=123),
                message=SimpleNamespace(chat=SimpleNamespace(type="private",id=123)),data="stars:STANDARD",answer=AsyncMock())
            bot=SimpleNamespace(send_invoice=AsyncMock())
            await sandbox.invoice(cb,bot)
            self.assertEqual(bot.send_invoice.call_args.kwargs["currency"],"XTR")
            self.assertEqual(bot.send_invoice.call_args.kwargs["provider_token"],"")
            self.assertEqual(bot.send_invoice.call_args.kwargs["prices"][0].amount,200)
            q=SimpleNamespace(from_user=SimpleNamespace(id=456),answer=AsyncMock())
            await sandbox.checkout(q)
            self.assertEqual(q.answer.call_args.kwargs["ok"],False)

    async def test_no_production_token_fallback(self):
        for token in ("","same-token"):
            with patch.dict(os.environ,{"BOT_TOKEN":"same-token","NORDKEY_STARS_TEST_TOKEN":token}):
                with self.assertRaises(RuntimeError):
                    await sandbox.main()

    async def test_expired_order_is_recorded_without_grant(self):
        p,a=await self.order()
        async with db.db_connection() as c:
            await c.execute("UPDATE stars_orders SET expires_at='2000-01-01T00:00:00+00:00'")
            await c.commit()
        self.assertFalse(await stars.approve(123,p,a,"XTR","checkout"))
        result=await stars.receive(123,p,a,"XTR","late")
        self.assertEqual(result["state"],"needs_refund")
        self.assertIsNone(await db.get_active_subscription(123))

    async def test_old_prices_cancelled_and_paid_receipt_preserved(self):
        with patch.object(stars,"STARS_PRICES",{"STANDARD":1,"PREMIUM":5}):
            p,a=await self.order()
            first=await stars.receive(123,p,a,"XTR","historic")
            approved,old_amount=await self.order(qid="old-approved")
            pending,_=await stars.create_order(456,"PREMIUM")
        await stars.init()
        self.assertFalse(await stars.approve(123,approved,old_amount,"XTR","old-approved"))
        self.assertFalse(await stars.approve(456,pending,5,"XTR","old-pending"))
        repeated=await stars.receive(123,p,a,"XTR","historic")
        self.assertTrue(repeated["duplicate"])
        self.assertEqual(repeated["id"],first["id"])
        self.assertEqual((await stars.history(123))[0][1],1)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],first["end"])
        new,new_amount=await stars.create_order(123,"STANDARD")
        self.assertEqual(new_amount,200)
        self.assertTrue(await stars.approve(123,new,200,"XTR","new-approved"))
        self.assertFalse(await stars.approve(123,new,1,"XTR","wrong-amount"))
        late=await stars.receive(123,approved,1,"XTR","late-old")
        self.assertEqual(late["state"],"needs_refund")
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],first["end"])

    async def test_approved_prices_exact(self):
        self.assertEqual(dict(stars.STARS_PRICES),{"STANDARD":200,"PREMIUM":1000})
        p,a=await self.order("PREMIUM")
        self.assertEqual(a,1000)
        self.assertFalse(await stars.approve(123,p,999,"XTR","checkout"))
        granted=await stars.receive(123,p,a,"XTR","premium")
        self.assertEqual(granted["state"],"granted")
        self.assertEqual((await stars.history(123))[0][1],1000)
        self.assertEqual((await db.get_active_subscription(123))["tariff_code"],"PREMIUM")
