import os
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch,AsyncMock
from types import SimpleNamespace as S
from database import db
from services import stars, stars_live as live
from services.ratelimit import RateLimitMiddleware
from services.i18n import UserLanguageMiddleware


class LiveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(tmp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        await live.init()
        await db.register_user(123,None,None)
        await db.register_user(456,None,None)
        self.env=patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"123","NORDKEY_STARS_LIVE_PILOT":"false","NORDKEY_STARS_LEGAL_CONFIRMED":"false","ADMIN_TEST_CREDIT_ENABLED":"false"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.vpn=S(health={"primary":S(ok=True,xray_state="running",checked_at=datetime.now(timezone.utc))})

    async def approved(self,plan="STANDARD",qid="q"):
        payload,amount=await live.create(123,plan)
        self.assertTrue(payload.startswith(stars.LIVE_PREFIX))
        self.assertFalse(await stars.approve(123,payload,amount,"XTR","test"))
        self.assertTrue(await live.approve(123,payload,amount,"XTR",qid))
        return payload,amount

    def tx(self,payload,amount,charge,refund=False):
        partner=S(type="user",user=S(id=123),invoice_payload=payload,transaction_type="invoice_payment")
        return S(id=charge,amount=-amount if refund else amount,nanostar_amount=0,source=None if refund else partner,receiver=partner if refund else None)

    async def test_pilot_requires_all_flags_and_scan(self):
        self.assertIsNotNone(await live.pilot_reason(123,self.vpn))
        os.environ["NORDKEY_STARS_LIVE_PILOT"]="true"
        self.assertIsNotNone(await live.pilot_reason(123,self.vpn))
        os.environ["NORDKEY_STARS_LEGAL_CONFIRMED"]="true"
        self.assertIsNotNone(await live.pilot_reason(123,self.vpn))
        fake=S(get_star_transactions=AsyncMock(return_value=S(transactions=[])))
        self.assertEqual(await live.reconcile(fake),(True,0))
        self.assertIsNone(await live.pilot_reason(123,self.vpn))
        self.assertIsNotNone(await live.pilot_reason(456,self.vpn))
        os.environ["ADMIN_TEST_CREDIT_ENABLED"]="true"
        self.assertIsNotNone(await live.pilot_reason(123,self.vpn))

    async def test_real_settlement_even_while_disabled_and_no_rub_balance(self):
        p,a=await self.approved()
        self.assertEqual(a,200)
        result=await live.receive(123,p,a,"XTR","real")
        duplicate=await live.receive(123,p,a,"XTR","real")
        self.assertEqual(result["id"],duplicate["id"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(await db.get_balance(123),0)
        self.assertEqual((await db.get_active_subscription(123))["tariff_code"],"STANDARD")
        self.assertEqual((await live.history(123))[0][1],200)
        self.assertEqual(await live.history(456),[])

    async def test_reconcile_missed_payment_and_refund(self):
        p,a=await self.approved()
        incoming=self.tx(p,a,"missed")
        fake=S(get_star_transactions=AsyncMock(return_value=S(transactions=[incoming])))
        self.assertEqual(await live.reconcile(fake),(True,0))
        self.assertIsNotNone(await db.get_active_subscription(123))
        outgoing=self.tx(p,a,"missed",True)
        fake.get_star_transactions.return_value=S(transactions=[outgoing,incoming])
        self.assertEqual(await live.reconcile(fake),(True,0))
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertEqual((await live.history(123))[0][2],"refunded")
        self.assertEqual(await live.reconcile(fake),(True,0))

    async def test_reconcile_already_refunded_never_grants(self):
        p,a=await self.approved()
        fake=S(get_star_transactions=AsyncMock(return_value=S(transactions=[self.tx(p,a,"already",True),self.tx(p,a,"already")])))
        self.assertEqual(await live.reconcile(fake),(True,0))
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertEqual((await live.history(123))[0][2],"refunded")

    async def test_ambiguous_refund_blocks_repeat_until_confirmed(self):
        p,a=await self.approved()
        r=await live.receive(123,p,a,"XTR","refund")
        fake=S(refund_star_payment=AsyncMock(side_effect=TimeoutError()))
        self.assertEqual(await live.refund(fake,r["id"]),(123,"refund_pending"))
        with self.assertRaises(ValueError):
            await live.refund(fake,r["id"])
        self.assertEqual(fake.refund_star_payment.await_count,1)
        self.assertIsNotNone(await db.get_active_subscription(123))
        reconcile_bot=S(get_star_transactions=AsyncMock(return_value=S(transactions=[self.tx(p,a,"refund",True),self.tx(p,a,"refund")])))
        self.assertEqual(await live.reconcile(reconcile_bot),(True,0))
        self.assertIsNone(await db.get_active_subscription(123))

    async def test_old_period_refund_requires_review_before_api(self):
        p,a=await self.approved()
        first=await live.receive(123,p,a,"XTR","one")
        p,a=await self.approved(qid="q2")
        await live.receive(123,p,a,"XTR","two")
        bot=S(refund_star_payment=AsyncMock())
        with self.assertRaises(ValueError):
            await live.refund(bot,first["id"])
        bot.refund_star_payment.assert_not_awaited()

    async def test_financial_events_not_rate_limited_or_language_lookup(self):
        event=S(from_user=S(id=123),successful_payment=S(currency="XTR"))
        handler=AsyncMock()
        limiter=RateLimitMiddleware(lambda uid:False,capacity=0)
        await limiter(handler,event,{})
        handler.assert_awaited_once()
        with patch.object(db,"get_user_language",AsyncMock(side_effect=RuntimeError)):
            await UserLanguageMiddleware()(handler,event,{})
        self.assertEqual(handler.await_count,2)

    async def test_live_precheckout_off_and_success_handler(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
            with patch.object(bot,"vpn_service",self.vpn):
                p,a=await live.create(123,"STANDARD")
                q=S(from_user=S(id=123),invoice_payload=p,total_amount=a,currency="XTR",id="q",answer=AsyncMock())
                await bot.stars_pre_checkout(q)
                self.assertFalse(q.answer.call_args.kwargs["ok"])
                self.assertTrue(await live.approve(123,p,a,"XTR","q"))
                m=S(from_user=S(id=123),successful_payment=S(currency="XTR",invoice_payload=p,total_amount=a,telegram_payment_charge_id="live"),answer=AsyncMock())
                await bot.stars_successful_payment(m)
                self.assertIn("Платёж получен",m.answer.call_args.args[0])
                await bot.stars_successful_payment(m)
                self.assertIn("Платёж уже учтён",m.answer.call_args.args[0])

    async def test_incomplete_scan_blocks_new_sales(self):
        tx=S(id="unrelated",amount=1,source=None,receiver=None)
        fake=S(get_star_transactions=AsyncMock(return_value=S(transactions=[tx]*100)))
        with patch.object(live,"MAX_PAGES",2):
            self.assertEqual(await live.reconcile(fake),(False,0))
        self.assertFalse((await live.scan_state())[1])

    async def test_real_invoice_owner_only_after_ready(self):
        os.environ["NORDKEY_STARS_LIVE_PILOT"]="true"
        os.environ["NORDKEY_STARS_LEGAL_CONFIRMED"]="true"
        await live.reconcile(S(get_star_transactions=AsyncMock(return_value=S(transactions=[]))))
        self.vpn.desired=AsyncMock(return_value=S(id="primary",client=S(config=S(inbounds={"STANDARD":1,"PREMIUM":2}))))
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
            fake=S(send_invoice=AsyncMock())
            with patch.object(bot,"vpn_service",self.vpn),patch.object(bot,"bot",fake):
                def cb(uid):
                    return S(from_user=S(id=uid),message=S(chat=S(id=uid,type="private"),answer=AsyncMock()),
                             data="owner:sl:plan:STANDARD",answer=AsyncMock())
                await bot.stars_live_callback(cb(456))
                fake.send_invoice.assert_not_awaited()
                await bot.stars_live_callback(cb(123))
                kwargs=fake.send_invoice.call_args.kwargs
                self.assertEqual(kwargs["chat_id"],123)
                self.assertEqual(kwargs["currency"],"XTR")
                self.assertEqual(kwargs["provider_token"],"")
                self.assertTrue(kwargs["payload"].startswith(stars.LIVE_PREFIX))
                self.assertEqual(kwargs["prices"][0].amount,200)
                # The invoice alone never activates a subscription.
                self.assertIsNone(await db.get_active_subscription(123))
                q=S(from_user=S(id=123),invoice_payload=kwargs["payload"],total_amount=200,currency="XTR",id="q",answer=AsyncMock())
                await bot.stars_pre_checkout(q)
                self.assertTrue(q.answer.call_args.kwargs["ok"])
                self.assertIsNone(await db.get_active_subscription(123))
