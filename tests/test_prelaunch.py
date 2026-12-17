"""Reproducible bounded load checks using temporary SQLite and synthetic users."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import finance, readiness
from services.i18n import language
from services.ratelimit import RateLimitMiddleware


class PrelaunchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR=Path(temp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()

    async def bounded(self, calls, count=12):
        semaphore=asyncio.Semaphore(count)
        async def run(fn):
            async with semaphore:
                return await fn()
        return await asyncio.gather(*(run(fn) for fn in calls),return_exceptions=True)

    async def register(self, users, funds=False):
        for uid in users:
            await db.register_user(uid,None,"Synthetic")
            if funds:
                await db.admin_credit_test_balance(1,uid,100000,f"load-{uid}")

    async def test_purchase_96_confirmations_24_users(self):
        users=list(range(1000,1024))
        await self.register(users,True)
        tokens={uid:(await db.create_purchase_intent(uid,"STANDARD"))["token"] for uid in users}
        results=await self.bounded([lambda uid=uid:db.confirm_purchase(uid,tokens[uid])
                                    for uid in users for _ in range(4)])
        self.assertEqual(sum(isinstance(x,dict) for x in results),24)
        self.assertEqual(sum(isinstance(x,db.PurchaseAlreadyConfirmedError) for x in results),72)
        self.assertEqual((await finance.summary("all"))["wallet"]["purchase"],{"count":24,"sum":720000})
        self.assertEqual((await finance.summary("all"))["cash"],{})
        for uid in users:
            self.assertEqual(await db.get_balance(uid),70000)
            self.assertEqual((await db.get_active_subscription(uid))["tariff_code"],"STANDARD")
        async with db.db_connection() as conn:
            async with conn.execute("SELECT COUNT(*) FROM subscription_periods") as cur:
                self.assertEqual((await cur.fetchone())[0],24)

    async def test_promo_and_start_concurrent_limits(self):
        promo_users=list(range(2000,2024))
        start_users=list(range(3000,3012))
        await self.register(promo_users+start_users)
        await db.create_promo("LOAD_PROMO","STANDARD",5,7)
        results=await self.bounded([lambda uid=uid:db.redeem_promo(uid,"LOAD_PROMO") for uid in promo_users])
        self.assertEqual(sum(isinstance(x,dict) for x in results),7)
        self.assertEqual(sum(isinstance(x,ValueError) for x in results),17)
        self.assertEqual((await db.list_promos())[0]["used"],7)
        result=await self.bounded([lambda uid=uid:db.purchase_tariff(uid,"START")
                                   for uid in start_users for _ in range(2)])
        self.assertEqual(sum(isinstance(x,dict) for x in result),12)
        self.assertEqual(sum(isinstance(x,db.StartAlreadyUsedError) for x in result),12)
        self.assertEqual((await db.get_admin_stats())["active"],{"STANDARD":7,"START":12})

    async def test_preflight_payment_off_and_document_routes(self):
        await db.register_user(123,None,"Tester")
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123"}):
            import bot
            with patch.object(bot,"vpn_service",None):
                state=await readiness.snapshot(None)
                self.assertTrue(state["schema"])
                self.assertEqual(state["panels"],[])
                screen,kb=await bot.preflight_screen()
                self.assertIn("Платёжная система отключена",screen)
                self.assertIn("Утвердить документы",screen)
                msg=SimpleNamespace(from_user=SimpleNamespace(id=456),chat=SimpleNamespace(id=456,type="private"),
                                    text="/admin_preflight",answer=AsyncMock())
                await bot.admin_preflight_handler(msg)
                self.assertEqual(msg.answer.call_args.args[0],"Команда недоступна.")
            for code in ("ru","en"):
                token=language.set(code)
                try:
                    for data,fn in (("menu:documents",bot.info_handler),("menu:rules",bot.info_handler),
                                    ("menu:privacy",bot.info_handler),("balance:top_up",bot.balance_top_up_handler),
                                    ("deposit:300",bot.deposit_amount_handler)):
                        cb=SimpleNamespace(data=data,from_user=SimpleNamespace(id=123),
                            message=SimpleNamespace(edit_text=AsyncMock(),chat=SimpleNamespace(type="private",id=123)),
                            answer=AsyncMock())
                        await fn(cb)
                        args=cb.message.edit_text.call_args
                        self.assertIn("NORDKEY",args.args[0])
                        callbacks=[b.callback_data for row in args.kwargs["reply_markup"].inline_keyboard for b in row]
                        self.assertIn("menu:home",callbacks)
                        self.assertFalse(any(c and c.startswith("deposit:") for c in callbacks))
                finally:
                    language.reset(token)
            self.assertEqual(await db.get_balance(123),0)
            self.assertEqual((await finance.summary())["pending"],(0,0))

    async def test_64_heavy_requests_bounded(self):
        limiter=RateLimitMiddleware(lambda uid:False)
        release=asyncio.Event()
        async def work(event,data):
            await release.wait()
            return "ok"
        def event(uid):
            return SimpleNamespace(from_user=SimpleNamespace(id=uid),data="vpn:key",answer=AsyncMock())
        with patch.object(db,"get_user_language",AsyncMock(return_value="ru")):
            tasks=[asyncio.create_task(limiter(work,event(uid),{})) for uid in range(64)]
            await asyncio.sleep(.01)
            self.assertEqual(len(limiter.busy),16)
            self.assertEqual(limiter.blocked,48)
            release.set()
            result=await asyncio.gather(*tasks)
        self.assertEqual(result.count("ok"),16)
        self.assertEqual(limiter.busy,set())
