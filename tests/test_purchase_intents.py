"""One-time purchase receipts: balance, period and intent commit atomically."""
import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
from database import db
from services import operations
from services.i18n import language


class PurchaseIntentsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH","get_current_time"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR/"test.db"
        self.now=datetime(2026,12,17,tzinfo=timezone.utc)
        db.get_current_time=lambda:self.now.isoformat(timespec="seconds")
        await db.init_db()
        for uid in (123,456):
            await db.register_user(uid,None,"Test")
            await db.admin_credit_test_balance(1,uid,300000,f"initial-{uid}")

    async def purchase_count(self,uid=123):
        async with db.db_connection() as conn:
            cur=await conn.execute("SELECT COUNT(*) FROM transactions WHERE telegram_id=? AND transaction_type='purchase'",(uid,))
            return (await cur.fetchone())[0]

    async def periods(self,uid=123):
        async with db.db_connection() as conn:
            cur=await conn.execute("SELECT COUNT(*) FROM subscription_periods p JOIN subscriptions s ON p.subscription_id=s.id WHERE s.telegram_id=?",(uid,))
            return (await cur.fetchone())[0]

    async def intent(self,code="STANDARD",uid=123):
        return (await db.create_purchase_intent(uid,code))["token"]

    async def test_parallel_confirmation_charges_once(self):
        token=await self.intent()
        calls=await asyncio.gather(*(db.confirm_purchase(123,token) for _ in range(6)),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,dict) for x in calls),1)
        self.assertEqual(sum(isinstance(x,db.PurchaseAlreadyConfirmedError) for x in calls),5)
        self.assertEqual(await db.get_balance(123),270000)
        self.assertEqual(await self.purchase_count(),1)
        self.assertEqual(await self.periods(),1)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],db.get_datetime_after_days(30,self.now.isoformat()))
        # Replay after reboot stays a duplicate even after expiry of the UI confirmation.
        await db.init_db()
        self.now+=timedelta(days=1)
        with self.assertRaises(db.PurchaseAlreadyConfirmedError):
            await db.confirm_purchase(123,token)
        self.assertEqual(await db.get_balance(123),270000)

    async def test_new_confirmation_deliberately_renews(self):
        first=await self.intent()
        sub=await db.confirm_purchase(123,first)
        second=await self.intent()
        self.assertNotEqual(first,second)
        renewal=await db.confirm_purchase(123,second)
        self.assertTrue(renewal["is_extension"])
        self.assertEqual(renewal["expires_at"],db.get_datetime_after_days(30,sub["expires_at"]))
        self.assertEqual(await db.get_balance(123),240000)
        self.assertEqual(await self.purchase_count(),2)
        self.assertEqual(await self.periods(),2)

    async def test_concurrent_select_reuses_current_token(self):
        intents=await asyncio.gather(*(db.create_purchase_intent(123,"STANDARD") for _ in range(5)))
        self.assertEqual(len({i["token"] for i in intents}),1)
        self.assertEqual(await db.get_balance(123),300000)
        self.assertEqual(await self.purchase_count(),0)

    async def test_reject_legacy_forged_and_other_user(self):
        token=await self.intent()
        for uid,value in ((456,token),(123,"STANDARD"),(123,"f"*32),(123,token.upper())):
            with self.assertRaises(db.PurchaseConfirmationError):
                await db.confirm_purchase(uid,value)
        self.assertEqual(await db.get_balance(123),300000)
        self.assertEqual(await db.get_balance(456),300000)
        self.assertEqual(await self.purchase_count(),0)
        await db.confirm_purchase(123,token)
        self.assertEqual(await self.purchase_count(),1)

    async def test_cancel_replace_and_expiry(self):
        first=await self.intent()
        latest=await self.intent("PREMIUM")
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,first)
        self.assertFalse(await db.cancel_purchase_intent(456,latest))
        self.assertTrue(await db.cancel_purchase_intent(123,latest))
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,latest)
        expire=await self.intent()
        self.now+=timedelta(minutes=db.PURCHASE_CONFIRM_MINUTES)
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,expire)
        self.assertEqual(await db.get_balance(123),300000)
        self.assertEqual(await self.purchase_count(),0)
        self.assertNotEqual(await self.intent(),expire)

    async def test_changed_price_rejected_without_charge(self):
        old=await self.intent()
        async with db.db_connection() as conn:
            await conn.execute("UPDATE tariffs SET price=35000 WHERE code='STANDARD'")
            await conn.commit()
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,old)
        self.assertEqual(await db.get_balance(123),300000)
        offer=await db.create_purchase_intent(123,"STANDARD")
        self.assertEqual(offer["tariff"]["price"],35000)
        self.assertNotEqual(offer["token"],old)
        await db.confirm_purchase(123,offer["token"])
        self.assertEqual(await db.get_balance(123),265000)

    async def test_changed_subscription_rejected(self):
        await db.confirm_purchase(123,await self.intent())
        pending=await self.intent()
        await operations.change_access(1,123,7,"grant")
        current=(await db.get_active_subscription(123))["expires_at"]
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,pending)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],current)
        self.assertEqual(await db.get_balance(123),270000)

    async def test_insufficient_balance_and_safe_retry(self):
        await db.register_user(789,None,"Zero")
        token=await self.intent(uid=789)
        with self.assertRaises(ValueError):
            await db.confirm_purchase(789,token)
        self.assertEqual(await db.get_balance(789),0)
        self.assertIsNone(await db.get_active_subscription(789))
        self.assertEqual(await self.purchase_count(789),0)
        await db.admin_credit_test_balance(1,789,30000,"fund-789")
        await db.confirm_purchase(789,token)
        self.assertEqual(await self.purchase_count(789),1)
        self.assertEqual(await db.get_balance(789),0)

    async def test_start_once_and_paid_upgrade(self):
        token=await self.intent("START")
        await db.confirm_purchase(123,token)
        with self.assertRaises(db.PurchaseAlreadyConfirmedError):
            await db.confirm_purchase(123,token)
        with self.assertRaises(db.StartAlreadyUsedError):
            await self.intent("START")
        self.assertEqual(await self.purchase_count(),0)
        self.now+=timedelta(days=5)
        res=await db.confirm_purchase(123,await self.intent("STANDARD"))
        self.assertEqual(res["expires_at"],db.get_datetime_after_days(30,self.now.isoformat()))
        self.assertEqual(await self.purchase_count(),1)
        self.assertEqual(await db.get_balance(123),270000)
        self.assertTrue(await db.has_used_start(123))

    async def test_receipt_write_failure_rolls_back_money_and_period(self):
        token=await self.intent()
        async with db.db_connection() as conn:
            await conn.execute("""CREATE TRIGGER fail_completion BEFORE UPDATE ON purchase_intents
                WHEN NEW.state='completed' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
            await conn.commit()
        with self.assertRaises(aiosqlite.IntegrityError):
            await db.confirm_purchase(123,token)
        self.assertEqual(await db.get_balance(123),300000)
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertEqual(await self.purchase_count(),0)
        self.assertEqual(await self.periods(),0)
        async with db.db_connection() as conn:
            await conn.execute("DROP TRIGGER fail_completion")
            await conn.commit()
        await db.confirm_purchase(123,token)
        self.assertEqual(await self.purchase_count(),1)

    async def test_telegram_double_click_and_cancel(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        def cb(data):
            return SimpleNamespace(data=data,from_user=SimpleNamespace(id=123),
                answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(type="private"),edit_text=AsyncMock()))
        with patch.object(bot,"vpn_service",None):
            old=cb("tariff:buy:STANDARD")
            await bot.tariff_purchase_handler(old)
            old.message.edit_text.assert_not_awaited()
            self.assertEqual(await self.purchase_count(),0)
            select=cb("tariff:select:STANDARD")
            await bot.tariff_select_handler(select)
            kb=select.message.edit_text.await_args.kwargs["reply_markup"]
            button=kb.inline_keyboard[0][0]
            self.assertLessEqual(len(button.callback_data.encode()),64)
            a,b=cb(button.callback_data),cb(button.callback_data)
            await asyncio.gather(bot.tariff_purchase_handler(a),bot.tariff_purchase_handler(b))
            self.assertEqual(await self.purchase_count(),1)
            self.assertEqual(await db.get_balance(123),270000)
            self.assertEqual(sum(x.message.edit_text.await_count for x in (a,b)),1)
            await bot.tariff_select_handler(select)
            kb=select.message.edit_text.await_args.kwargs["reply_markup"]
            confirm=kb.inline_keyboard[0][0].callback_data
            cancel=kb.inline_keyboard[1][0].callback_data
            await bot.tariff_cancel_handler(cb(cancel))
            retry=cb(confirm)
            await bot.tariff_purchase_handler(retry)
            retry.message.edit_text.assert_not_awaited()
            self.assertEqual(await self.purchase_count(),1)

    async def test_replay_in_english(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        token=await self.intent()
        await db.confirm_purchase(123,token)
        ctx=language.set("en")
        try:
            action=SimpleNamespace(data="tariff:buy:"+token,from_user=SimpleNamespace(id=123),
                answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(type="private"),edit_text=AsyncMock()))
            await bot.tariff_purchase_handler(action)
            self.assertIn("already confirmed",action.answer.await_args.args[0])
            self.assertIn("No additional charge",action.answer.await_args.args[0])
        finally:
            language.reset(ctx)
