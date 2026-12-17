import os
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace as S
from database import db
from services import growth, stars, stars_live as live, commerce_docs, monitoring, notices

class GrowthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(tmp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        env=patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"123","NORDKEY_REFERRALS_ENABLED":"true",
            "NORDKEY_STARS_PUBLIC_ENABLED":"true","NORDKEY_STARS_LIVE_PILOT":"false"})
        env.start()
        self.addCleanup(env.stop)
        await db.init_db()
        await live.init()
        await growth.init()
        for uid in (123,456):
            await db.register_user(uid,None,None)
        token=(await db.get_referral_summary(456))["token"]
        for uid in (789,987):
            await db.register_user(uid,None,None,referral_token=token)
        t="Synthetic terms"; p="Synthetic privacy"
        self.docs=commerce_docs.Documents(t,p,commerce_docs.digest_for(t,p))
        async with db.db_connection() as c:
            await c.execute("UPDATE growth_settings SET value=? WHERE key='referrals_started'",(db.get_datetime_after_days(-90),))
            await c.commit()
        await live._save_scan(True,0)

    async def pay(self,uid,tag,public=True):
        payload,amount=await live.create(uid,"STANDARD",documents=self.docs if public else None)
        self.assertTrue(await live.approve(uid,payload,amount,"XTR","q-"+tag,self.docs.digest if public else None))
        result=await live.receive(uid,payload,amount,"XTR","charge-"+tag)
        self.assertEqual(result["state"],"granted")
        return result

    async def age(self,receipt,days=22):
        async with db.db_connection() as c:
            await c.execute("UPDATE stars_payments SET created_at=? WHERE id=?",(db.get_datetime_after_days(-days),receipt["id"]))
            await c.commit()

    async def refund(self,receipt):
        self.assertEqual((await live.refund(S(refund_star_payment=AsyncMock(return_value=True)),receipt["id"]))[1],"refunded")

    async def test_hold_once_and_refund_of_redeemed_purchase(self):
        source=await self.pay(789,"friend")
        self.assertEqual(await growth.award(),0)
        await self.age(source)
        self.assertEqual(sum(await asyncio.gather(growth.award(),growth.award())),1)
        self.assertEqual(await growth.award(),0)
        self.assertEqual(await growth.balance(456),(3,0,0))
        pay=await self.pay(456,"inviter")
        self.assertEqual(pay["bonus_days"],3)
        async with db.db_connection() as c:
            row=await stars._one(c,"SELECT period_start,period_end FROM stars_payments WHERE id=?",(pay["id"],))
        self.assertEqual(row[1],db.get_datetime_after_days(33,row[0]))
        self.assertEqual(await growth.balance(456),(0,3,0))
        await self.refund(pay)
        self.assertEqual(await growth.balance(456),(3,0,0))
        await self.refund(source)
        self.assertEqual(await growth.balance(456),(0,0,3))

    async def test_refund_before_hold_and_test_pilot_never_reward(self):
        one=await self.pay(789,"refund")
        await self.age(one)
        await self.refund(one)
        fake=await self.pay(987,"pilot",public=False)
        await self.age(fake)
        self.assertEqual(await growth.award(),0)
        self.assertEqual(await growth.balance(456),(0,0,0))

    async def test_late_source_refund_marks_review_and_keeps_other_users_access(self):
        source=await self.pay(789,"friend")
        await self.age(source)
        self.assertEqual(await growth.award(),1)
        pay=await self.pay(456,"redeem")
        await self.refund(source)
        self.assertEqual((await growth.counts())["review"],1)
        self.assertEqual((await growth.review_rows())[0],(456,789,source["id"],pay["id"]))
        self.assertEqual((await db.get_active_subscription(456))["expires_at"],pay["end"])
        self.assertEqual(await growth.award(),0)

    async def test_disabled_or_bad_scan_and_stars_analytics(self):
        one=await self.pay(789,"public")
        await self.age(one)
        await self.pay(123,"pilot",public=False)
        os.environ["NORDKEY_REFERRALS_ENABLED"]="false"
        self.assertEqual(await growth.award(),0)
        os.environ["NORDKEY_REFERRALS_ENABLED"]="true"
        await live._save_scan(False,1)
        self.assertEqual(await growth.award(),0)
        stats=await growth.analytics("all")
        self.assertEqual(stats["states"],{"granted":(1,200)})
        self.assertEqual(stats["buyers"],1)
        self.assertEqual((await growth.analytics("7"))["states"],{})
        await self.refund(one)
        self.assertEqual((await growth.analytics("all"))["states"],{"refunded":(1,200)})

    async def test_monitor_payment_debounce_and_recovery(self):
        sender=S(send_message=AsyncMock())
        await monitoring.record_payment_check(False,1)
        await monitoring.deliver_once(sender,123,set())
        sender.send_message.assert_not_awaited()
        await monitoring.record_payment_check(False,1)
        await monitoring.deliver_once(sender,123,set())
        self.assertIn("Сверка Stars",sender.send_message.call_args.args[1])
        await monitoring.deliver_once(sender,123,set())
        self.assertEqual(sender.send_message.await_count,1)
        await monitoring.record_payment_check(True,0)
        await monitoring.record_payment_check(True,0)
        await monitoring.deliver_once(sender,123,set())
        self.assertEqual(sender.send_message.await_count,2)

    async def test_notice_for_already_expired_and_not_for_replaced(self):
        await db.purchase_tariff(456,"START")
        async with db.db_connection() as c:
            await c.execute("UPDATE subscriptions SET expires_at=?,status='expired' WHERE telegram_id=456",(db.get_current_time(),))
            await c.commit()
        notice=(await db.get_due_subscription_notices())[0]
        self.assertEqual(notice["stage"],"expired")
        self.assertTrue(await db.notice_is_current(notice))
        await self.pay(456,"new")
        self.assertFalse(await db.notice_is_current(notice))
        self.assertEqual(await db.get_due_subscription_notices(),[])

    async def test_migration_keeps_real_payments_and_referrals(self):
        pay=await self.pay(789,"before_migration")
        async with db.db_connection() as c:
            await c.execute("DROP TABLE stars_referral_rewards")
            await c.execute("DROP TABLE growth_settings")
            await c.commit()
        await growth.init()
        await growth.init()
        self.assertEqual((await live.history(789))[0][0],pay["id"])
        self.assertEqual((await db.get_referral_summary(456))["invited"],2)
        self.assertEqual(await growth.balance(456),(0,0,0))
