"""Public checkout uses genuine XTR ledger, with network calls mocked."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace as S

from database import db
from services import commerce_docs, stars, stars_live as live


class PublicStarsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(tmp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        self.env=patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"123",
            "NORDKEY_STARS_LIVE_PILOT":"true","NORDKEY_STARS_LEGAL_CONFIRMED":"true",
            "ADMIN_TEST_CREDIT_ENABLED":"false","NORDKEY_STARS_PUBLIC_ENABLED":"true",
            "NORDKEY_STARS_PUBLIC_DOCUMENTS_CONFIRMED":"true","XUI_CHECK_ONLY":"false",
            "BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"})
        self.env.start()
        self.addCleanup(self.env.stop)
        await db.init_db()
        await live.init()
        await db.register_user(123,None,None)
        await db.register_user(456,None,None)
        self.vpn=S(health={"primary":S(ok=True,xray_state="running",checked_at=datetime.now(timezone.utc))},
            desired=AsyncMock(return_value=S(id="primary",client=S(config=S(inbounds={"STANDARD":1,"PREMIUM":2})))))
        self.fake=S(send_invoice=AsyncMock(),refund_star_payment=AsyncMock(return_value=True))
        import bot
        self.bot=bot
        for key,val in (("vpn_service",self.vpn),("bot",self.fake)):
            p=patch.object(bot,key,val)
            p.start()
            self.addCleanup(p.stop)
        await live._save_scan(True,0)

    def docs(self):
        (db.DATA_DIR/"commerce_terms.txt").write_text("Synthetic purchase terms used exclusively in an automated local test. "*2,encoding="utf-8")
        (db.DATA_DIR/"commerce_privacy.txt").write_text("Synthetic privacy terms used exclusively in an automated local test. "*2,encoding="utf-8")
        return commerce_docs.load()

    async def pilot(self):
        payload,amount=await live.create(123,"STANDARD")
        self.assertTrue(await live.approve(123,payload,amount,"XTR","pilot-q"))
        receipt=await live.receive(123,payload,amount,"XTR","pilot-charge")
        self.assertEqual(await live.refund(self.fake,receipt["id"]),(123,"refunded"))
        self.assertTrue(await live.pilot_refunded())

    def callback(self,code="STANDARD",digest=None,uid=456):
        return S(from_user=S(id=uid),message=S(chat=S(id=uid,type="private"),answer=AsyncMock()),
                 data=f"stars:accept:{code}:{digest or commerce_docs.load().digest[:32]}",answer=AsyncMock())

    def checkout(self,payload,amount=200,uid=456):
        return S(from_user=S(id=uid),invoice_payload=payload,total_amount=amount,currency="XTR",id="public-q",answer=AsyncMock())

    async def test_gates_documents_pilot_and_scan(self):
        self.assertIsNotNone(await live.public_reason(self.vpn))
        self.docs()
        self.assertIn("возврат",await live.public_reason(self.vpn))
        await self.bot.public_stars_accept(self.callback())
        self.fake.send_invoice.assert_not_awaited()
        await self.pilot()
        self.assertIsNone(await live.public_reason(self.vpn))
        await live._save_scan(False,0)
        self.assertIsNotNone(await live.public_reason(self.vpn))
        await live._save_scan(True,0)
        os.environ["NORDKEY_STARS_PUBLIC_DOCUMENTS_CONFIRMED"]="false"
        self.assertIsNone(commerce_docs.load())
        self.assertIsNotNone(await live.public_reason(self.vpn))

    async def test_public_invoice_acceptance_settlement_and_duplicate(self):
        docs=self.docs()
        await self.pilot()
        await self.bot.public_stars_accept(self.callback(digest="0"*32))
        self.fake.send_invoice.assert_not_awaited()
        await self.bot.public_stars_accept(self.callback())
        kwargs=self.fake.send_invoice.call_args.kwargs
        self.assertEqual((kwargs["chat_id"],kwargs["currency"],kwargs["provider_token"],kwargs["prices"][0].amount),(456,"XTR","",200))
        payload=kwargs["payload"]
        self.assertIsNone(await db.get_active_subscription(456))
        async with db.db_connection() as c:
            row=await stars._one(c,"SELECT o.terms_digest,o.accepted_at,t.terms_text,t.privacy_text FROM stars_orders o JOIN stars_terms_versions t ON o.terms_digest=t.digest WHERE o.token=?",(stars.decode(payload,live.PREFIX),))
        self.assertEqual((row[0],row[2],row[3]),(docs.digest,docs.terms,docs.privacy))
        self.assertTrue(row[1])
        q=self.checkout(payload,uid=123)
        await self.bot.stars_pre_checkout(q)
        self.assertFalse(q.answer.call_args.kwargs["ok"])
        q=self.checkout(payload,amount=1000)
        await self.bot.stars_pre_checkout(q)
        self.assertFalse(q.answer.call_args.kwargs["ok"])
        q=self.checkout(payload)
        await self.bot.stars_pre_checkout(q)
        self.assertTrue(q.answer.call_args.kwargs["ok"])
        self.assertIsNone(await db.get_active_subscription(456))
        os.environ["NORDKEY_STARS_PUBLIC_ENABLED"]="false"
        first=await live.receive(456,payload,200,"XTR","public-charge")
        self.assertTrue((await live.receive(456,payload,200,"XTR","public-charge"))["duplicate"])
        self.assertEqual((await db.get_active_subscription(456))["tariff_code"],"STANDARD")
        self.assertEqual(await db.get_balance(456),0)
        self.assertEqual(await live.refund(self.fake,first["id"]),(456,"refunded"))
        self.assertIsNone(await db.get_active_subscription(456))

    async def test_pending_invoice_rejected_after_terms_change_or_pause(self):
        docs=self.docs()
        await self.pilot()
        payload,amount=await live.create(456,"PREMIUM",documents=docs)
        self.assertEqual(amount,1000)
        os.environ["NORDKEY_STARS_PUBLIC_ENABLED"]="false"
        q=self.checkout(payload,amount)
        await self.bot.stars_pre_checkout(q)
        self.assertFalse(q.answer.call_args.kwargs["ok"])
        os.environ["NORDKEY_STARS_PUBLIC_ENABLED"]="true"
        (db.DATA_DIR/"commerce_terms.txt").write_text(docs.terms+" Additional changed condition.",encoding="utf-8")
        q=self.checkout(payload,amount)
        await self.bot.stars_pre_checkout(q)
        self.assertFalse(q.answer.call_args.kwargs["ok"])
        self.assertFalse(await live.approve(456,payload,amount,"XTR","other"))
        await self.bot.public_stars_accept(self.callback("PREMIUM",docs.digest[:32]))
        self.fake.send_invoice.assert_not_awaited()

    async def test_old_balance_confirmation_blocked_start_unchanged(self):
        os.environ["NORDKEY_STARS_PUBLIC_ENABLED"]="false"
        old=await db.create_purchase_intent(456,"STANDARD")
        os.environ["NORDKEY_STARS_PUBLIC_ENABLED"]="true"
        with self.assertRaises(ValueError):
            await db.confirm_purchase(456,old["token"])
        fresh=await db.create_purchase_intent(456,"START")
        await db.confirm_purchase(456,fresh["token"])
        self.assertEqual((await db.get_active_subscription(456))["tariff_code"],"START")

    async def test_existing_pilot_ledger_migration_preserves_receipt(self):
        payload,amount=await live.create(123,"STANDARD")
        self.assertTrue(await live.approve(123,payload,amount,"XTR","pilot-q"))
        receipt=await live.receive(123,payload,amount,"XTR","old-charge")
        async with db.db_connection() as c:
            await c.execute("ALTER TABLE stars_orders DROP COLUMN accepted_at")
            await c.execute("ALTER TABLE stars_orders DROP COLUMN terms_digest")
            await c.execute("DROP TABLE stars_terms_versions")
            await c.commit()
        await live.init()
        self.assertEqual((await live.history(123))[0][0],receipt["id"])
        self.assertEqual(await live.order_details(123,payload),("STANDARD",None))
        self.assertEqual((await db.get_active_subscription(123))["tariff_code"],"STANDARD")
