"""Maintenance, debounce/outbox and bounded rate limiting regression tests."""
import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import monitoring
from services.ratelimit import RateLimitMiddleware
from services.servers import Health


class ServiceControlTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR", "DB_PATH"):
            self.addCleanup(setattr, db, key, getattr(db, key))
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR / "test.db"
        await db.init_db()
        for uid in (123,456):
            await db.register_user(uid, None, "Test")
            await db.admin_credit_test_balance(1,uid,100000,f"initial-{uid}")

    async def test_maintenance_atomic_and_persistent(self):
        receipt = await db.create_purchase_intent(123, "STANDARD")
        await db.confirm_purchase(123, receipt["token"])
        original = await db.get_active_subscription(123)
        balance = await db.get_balance(123)
        stale = await db.create_purchase_intent(123, "STANDARD")
        self.assertTrue(await db.set_maintenance(1,True))
        self.assertFalse(await db.set_maintenance(1,True))
        await db.init_db()
        self.assertTrue(await db.maintenance_enabled())
        with self.assertRaises(db.MaintenanceError):
            await db.create_purchase_intent(456,"START")
        with self.assertRaises(db.MaintenanceError):
            await db.confirm_purchase(123,stale["token"])
        with self.assertRaises(db.MaintenanceError):
            await db.purchase_tariff(456,"START")
        with self.assertRaises(db.MaintenanceError):
            await db.redeem_promo(456,"VALID")
        with self.assertRaises(db.PurchaseAlreadyConfirmedError):
            await db.confirm_purchase(123,receipt["token"])
        self.assertEqual(await db.get_balance(123),balance)
        self.assertEqual(await db.get_active_subscription(123),original)
        await db.set_maintenance(1,False)
        with self.assertRaises(db.PurchaseConfirmationError):
            await db.confirm_purchase(123,stale["token"])
        new = await db.create_purchase_intent(123,"STANDARD")
        await db.confirm_purchase(123,new["token"])
        self.assertLess(await db.get_balance(123),balance)

    async def test_monitor_debounce_persistence_and_retry(self):
        def probe(ok, state=None):
            return Health(ok,10,datetime.now(timezone.utc),xray_state=state)
        await monitoring.record_probe("primary",probe(True))
        await monitoring.record_probe("primary",probe(True))
        await monitoring.record_probe("primary",probe(False))
        await monitoring.record_probe("primary",probe(True))
        self.assertEqual((await monitoring.snapshot())[1],0)
        await monitoring.record_probe("primary",probe(False))
        await db.init_db()
        await monitoring.record_probe("primary",probe(True,"stop"))
        await monitoring.record_probe("primary",probe(False))
        self.assertEqual((await monitoring.snapshot())[0]["primary"][0],"down")
        self.assertEqual((await monitoring.snapshot())[1],1)
        await monitoring.record_probe("primary",probe(True))
        await monitoring.record_probe("primary",probe(True))
        self.assertEqual((await monitoring.snapshot())[1],2)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("network")))
        with self.assertRaises(RuntimeError):
            await monitoring.deliver_once(bot,1,{"primary"})
        self.assertEqual((await monitoring.snapshot())[1],2)
        bot.send_message = AsyncMock()
        await monitoring.deliver_once(bot,1,{"primary"})
        await monitoring.deliver_once(bot,1,{"primary"})
        self.assertEqual(bot.send_message.await_count,2)
        self.assertEqual((await monitoring.snapshot())[1],0)
        self.assertIn("Сбой",bot.send_message.call_args_list[0].args[1])
        self.assertIn("восстановилась",bot.send_message.call_args_list[1].args[1])

    async def test_admin_permissions_and_banner(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
                                    "ADMIN_TELEGRAM_ID":"123"}):
            import bot
            def msg(uid, text):
                return SimpleNamespace(from_user=SimpleNamespace(id=uid),
                                       chat=SimpleNamespace(type="private",id=uid),
                                       text=text,answer=AsyncMock())
            outsider = msg(456,"/admin_maintenance ON CONFIRM")
            await bot.admin_maintenance_handler(outsider)
            self.assertFalse(await db.maintenance_enabled())
            incomplete = msg(123,"/admin_maintenance ON")
            await bot.admin_maintenance_handler(incomplete)
            self.assertFalse(await db.maintenance_enabled())
            owner = msg(123,"/admin_maintenance ON CONFIRM")
            await bot.admin_maintenance_handler(owner)
            self.assertTrue(await db.maintenance_enabled())
            self.assertIn("Технические работы", await bot.get_home_text(456))
            self.assertIn("Технические работы", (await bot.tariff_screen(456))[0])
            self.assertIn("Техработы: включены",await bot.admin_status_text())
            await bot.admin_status_handler(outsider)
            self.assertEqual(outsider.answer.call_args.args[0],"Команда недоступна.")
            await bot.admin_maintenance_handler(msg(123,"/admin_maintenance OFF CONFIRM"))
            self.assertFalse(await db.maintenance_enabled())

    async def test_disabled_unused_panel_silent(self):
        health = Health(False,10,datetime.now(timezone.utc))
        for _ in range(3):
            await monitoring.record_probe("extra",health)
        self.assertEqual(await monitoring.snapshot(), ({},0))


class RateLimitTest(unittest.IsolatedAsyncioTestCase):
    def event(self,uid,data="menu:home",text=None):
        return SimpleNamespace(from_user=SimpleNamespace(id=uid),data=data,text=text,answer=AsyncMock())

    async def test_burst_cooldown_isolation_bounded(self):
        now = [0]
        limiter = RateLimitMiddleware(lambda uid: uid==1,clock=lambda:now[0],capacity=2,max_users=3)
        handler = AsyncMock(return_value="ok")
        event = self.event(2)
        with patch("database.db.get_user_language",AsyncMock(return_value="en")):
            for _ in range(2):
                self.assertEqual(await limiter(handler,event,{}),"ok")
            for _ in range(3):
                self.assertIsNone(await limiter(handler,event,{}))
            event.answer.assert_awaited_once()
            self.assertIn("Please wait",event.answer.call_args.args[0])
            self.assertEqual(await limiter(handler,self.event(3),{}),"ok")
            now[0] = 2
            self.assertEqual(await limiter(handler,event,{}),"ok")
            for _ in range(5):
                self.assertEqual(await limiter(handler,self.event(1,"owner:status"),{}),"ok")
            for uid in range(4,20):
                await limiter(handler,self.event(uid),{})
            self.assertLessEqual(len(limiter.buckets),3)
            self.assertEqual(limiter.blocked,3)

    async def test_heavy_concurrency_released(self):
        limiter = RateLimitMiddleware(lambda _:False,heavy_limit=1)
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(event,data):
            entered.set()
            await release.wait()
            raise RuntimeError("handler error")
        first = asyncio.create_task(limiter(handler,self.event(2,"vpn:key"),{}))
        await entered.wait()
        with patch("database.db.get_user_language",AsyncMock(return_value="ru")):
            self.assertIsNone(await limiter(AsyncMock(),self.event(2,"server:confirm:primary"),{}))
            self.assertIsNone(await limiter(AsyncMock(),self.event(3,"vpn:key"),{}))
        release.set()
        with self.assertRaises(RuntimeError):
            await first
        self.assertEqual(limiter.busy,set())
        self.assertEqual(await limiter(AsyncMock(return_value="ok"), self.event(3,"vpn:key"),{}),"ok")
